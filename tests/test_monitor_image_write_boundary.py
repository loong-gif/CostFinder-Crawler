from copy import deepcopy
import json
from pathlib import Path

import pytest

from utils import state_docs
from utils.monitor_image_gate import image_write_block
from utils.monitor_price_store import atomic_json, now
from utils.monitor_price_extract import extract_evidence
from utils.monitor_pending_sql import render_pending
from utils.monitor_price_writer import render_apply
from monitor_price_plan_support import SOURCE, _graph, _offer, _evidence
from utils.monitor_price_plan import build_plan
from utils.monitor_review_policy import event_status, failure_item, unexpected
from monitor_image_support import SERVICE_NAMES, image_offer, proof_plan
from monitor_price_writer_support import plan_for as rest_plan, state as writer_state


@pytest.mark.parametrize("method", ["Page.captureScreenshot", "Page.navigate"])
def test_run_4408_4563_cdp_command_timeout_is_a_render_retry(method):
    detail = f"rendered_browser_command_failed: {method}: CDP request timed out: {method}"
    item = failure_item(RuntimeError(detail), "render")
    assert item["reason"] == "rendered_page_timeout" and item["detail"] == detail
    assert not unexpected(item)
    assert event_status({"status": "review", "review": [item]}) == ("retryable", False)


def test_other_cdp_command_failure_stays_unexpected():
    item = failure_item(RuntimeError("rendered_browser_command_failed: Page.navigate: Cannot navigate to invalid URL"),
                        "render")
    assert item["reason"] == "RuntimeError" and unexpected(item)


def test_run_4408_slate_image_failure_precedes_empty_extraction():
    url = "https://slatemedspa.com/botox-promo"
    source = {"business_id": 4458, "url": url}
    graph = {
        "promotions": [{"business_id": 4458, "promotion_id": 3864, "source_url": url, "is_active": True}],
        "offers": [{"business_id": 4458, "promotion_id": 3864, "id": oid, "is_active": oid != 13841}
                   for oid in [13841, *range(19967, 19973)]],
        "items": [{"offer_item_id": iid, "offer_id": oid}
                  for iid, oid in zip([8660, *range(15170, 15176)], [13841, *range(19967, 19973)])],
        "services": [{"business_id": 4458, "service_id": sid} for sid in (4472, 4473)],
    }
    failure = {"reason": "HTTPError",
               "service": "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent"}
    evidence = {"url": url, "offers": [], "complete": False, "accessible": True,
                "page_title": "BOTOX $50 GIFT CARD PROMO - Slate Medspa", "observed_date": "2026-12-12",
                "markdown": "Home\n(877) 588-4646\nSchedule", "image_policy": {"hold_parent_fields": True},
                "image_failure": failure, "image_retry_reason": failure["reason"]}
    plan = build_plan(source, graph, evidence, {})
    assert plan["review"][0] == {**failure, "blocking": False}
    assert plan["operations"] == [] and event_status(plan) == ("retryable", False)


def test_shadow_keeps_parent_fields_and_image_siblings_while_text_price_updates():
    graph=_graph();image=deepcopy(graph['offers'][0]);image.update(id=99,offer_raw_text='Dysport $12/unit')
    graph['offers'].append(image)
    graph['items'].append({**graph['items'][0],'offer_item_id':98,'offer_id':99,'item_name':'Dysport','service_id':97})
    graph['services'].append({'service_id':97,'business_id':7,'service_name':'Dysport','service_area':None})
    raw=_offer(discount_price=400,offer_raw_text=_offer()['offer_raw_text'].replace('$350','$400'))
    evidence=_evidence([raw],complete=False,image_policy={'version':1,'depends_on_images':False,'hold_parent_fields':True})
    plan={**build_plan(SOURCE,graph,evidence,{}),'prepared_at':now()}
    assert plan['status']=='ready'
    assert not any(op['table']=='clinic_promotions' for op in plan['operations'])
    sql=render_apply(plan,{})
    updates=[line for line in sql.splitlines() if line.strip().startswith('update public.')]
    assert updates and not any('where id = 99' in line or 'offer_item_id = 98' in line for line in updates)
    # The image sibling is version-checked after the writes instead of being touched.
    assert "(99, " in next(l for l in sql.splitlines() if 'unexpected_row_or_trigger_change: promo_offer_master' in l)
    assert next(op for op in plan['operations'] if op['table']=='promo_offer_master')['values']['discount_price']==400


def test_final_boundary_requires_both_round_files_and_matching_capture(tmp_path):
    plan,proof=proof_plan(tmp_path)
    assert image_write_block(plan,tmp_path/'journals') is None
    (tmp_path/'b.png').unlink()
    assert image_write_block(plan,tmp_path/'journals')=='image_region_missing'
    atomic_json(tmp_path/'browser.json',{'url':'https://other'})
    assert image_write_block(plan,tmp_path/'journals')=='image_capture_proof_mismatch'


def test_empty_candidates_incomplete_proof_cannot_deactivate_or_change_parent(tmp_path):
    plan,proof=proof_plan(tmp_path,complete=False)
    for op in ({'table':'promo_offer_master','values':{'is_active':False}},
               {'table':'clinic_promotions','values':{'promotion_content':[]}}):
        plan['operations']=[op];plan['image_policy']['candidate_facts']=[]
        proof['reads']={'a':{'offers':[],'all_offers_extracted':False},'b':{'offers':[],'all_offers_extracted':False}}
        atomic_json(tmp_path/'dual.json',proof)
        assert image_write_block(plan,tmp_path/'journals')=='breakpoint_coverage_incomplete'


def test_image_writes_are_on_by_default_and_only_an_explicit_switch_off_stops_them(tmp_path):
    plan=rest_plan()
    plan['image_policy']={'depends_on_images':True,'dual_read_verified':True}
    # 没有控制文件：图片 offer 照常进入双读核验，不因开关停下
    assert render_pending(plan,{},tmp_path)['category']=='image_dual_read_required'
    atomic_json(tmp_path/'price_sync_control.json',{'image_write_enabled':False})
    receipt=render_pending(plan,{},tmp_path)
    assert receipt['category']=='image_writes_disabled' and receipt['status']=='review'
    assert not (tmp_path/'pending_sql').exists()


def test_text_plan_renders_pending_sql_without_any_control_file(tmp_path):
    plan={**rest_plan(),'prepared_at':now()};plan['image_policy']={'depends_on_images':False};plan['event_id']='first'
    receipt=render_pending(plan,{},tmp_path)
    assert receipt['status']=='pending_sql' and all(Path(path).is_file() for path in receipt['sql_paths'])


def test_hidden_iframe_skips_subtree_and_query_failure_keeps_unknown_visibility():
    from utils.monitor_rendered_cdp import frame_regions
    class Page:
        checked=[]
        def call(self,method,**params):
            if method=='DOM.getFrameOwner':
                self.checked.append(params['frameId'])
                if params['frameId']=='unknown':raise RuntimeError('frame_not_resolved')
                return {'backendNodeId':1}
            if method=='DOM.resolveNode':return {'object':{'objectId':'owner'}}
            return {'result':{'value':{'visible':False}}}
    tree={'childFrames':[{'frame':{'id':'hidden','url':'https://hidden'},
              'childFrames':[{'frame':{'id':'grandchild','url':'https://not-read'}}]},
              {'frame':{'id':'unknown','url':'https://unknown'}}]}
    page=Page();regions=frame_regions(page,tree)
    assert page.checked==['hidden','unknown']
    assert len(regions)==1 and regions[0]['visibility_known'] is False


def test_obscured_dom_and_dual_agreement_cannot_release_hidden_price(tmp_path,monkeypatch):
    candidate=image_offer()
    monkeypatch.setattr('utils.monitor_price_extract.blind_image_reads',lambda *a:{
        'accepted':[candidate],'rejected':[],'complete':True})
    class Client:
        def create_json_response(self,messages,**kw):
            assert candidate['offer_raw_text'] not in messages[1]['content']
            return {'offers':[candidate],'all_offers_extracted':True}
    browser={'accessible':True,'complete':False,'text':candidate['offer_raw_text'],
             'failures':['image_obscured'],'image_review_required':True,'image_write_enabled':True}
    evidence=extract_evidence({'url':'https://test'},browser,tmp_path,Client(),SERVICE_NAMES)
    assert not evidence['image_candidates'] and not evidence['complete']
    assert all(o['visibility']=='unverified' for o in evidence['offers'])
    assert evidence['image_rejections'][0]['reason']=='image_obscured'


def test_obscured_page_is_released_only_for_a_full_page_render(tmp_path):
    plan,proof=proof_plan(tmp_path)
    browser=json.loads((tmp_path/'browser.json').read_text())
    atomic_json(tmp_path/'browser.json',{**browser,'failures':['image_obscured'],'image_capture_mode':'archived_screenshots'})
    assert image_write_block(plan,tmp_path/'journals')=='image_obscured'
    atomic_json(tmp_path/'browser.json',{**browser,'failures':['image_obscured'],'image_capture_mode':'full_page'})
    assert image_write_block(plan,tmp_path/'journals') is None


def test_image_proof_age_uses_capture_time_not_new_plan_timestamp(tmp_path):
    from datetime import datetime, timedelta, timezone
    plan,proof=proof_plan(tmp_path)
    browser=json.loads((tmp_path/'browser.json').read_text())
    browser['captured_at']=(datetime.now(timezone.utc)-timedelta(hours=25)).isoformat()
    atomic_json(tmp_path/'browser.json',browser)
    plan['prepared_at']=now()
    assert image_write_block(plan,tmp_path/'journals')=='image_capture_expired_requires_refresh'


def test_image_offer_removal_needs_reads_that_cover_the_whole_capture(tmp_path):
    plan,proof=proof_plan(tmp_path)
    plan['operations']=[{'table':'promo_offer_master','action':'update','id':4,'values':{'is_active':False}}]
    assert image_write_block(plan,tmp_path/'journals') is None
    atomic_json(tmp_path/'dual.json',{**proof,'coverage_complete':False})
    assert image_write_block(plan,tmp_path/'journals')=='image_coverage_incomplete'


def test_shadow_images_reactivate_the_parent_without_touching_its_other_fields():
    graph=_graph();graph['promotions'][0]['is_active']=False;graph['offers'][0]['is_active']=False
    evidence=_evidence(complete=False,image_policy={'version':1,'depends_on_images':False,'hold_parent_fields':True})
    plan=build_plan(SOURCE,graph,evidence,{})
    assert plan['status']=='ready',plan['review']
    parent=next(op for op in plan['operations'] if op['table']=='clinic_promotions')
    assert parent['action']=='update' and parent['values']=={'is_active':True}
    assert not any(op['action']=='insert' for op in plan['operations'])


def test_pure_image_page_without_firecrawl_text_is_captured_by_ego_and_rendered_at_processing(tmp_path, monkeypatch,
                                                                                             css_site):
    from scripts.firecrawl_self_hosted_monitor import run_monitor
    from utils.ego_browser import firecrawl_shaped_result
    from utils.monitor_page_visibility import RENDER_AT_PROCESSING
    # 本机 Firecrawl /v1/scrape：页面只有图片，fastMode 拿不到正文
    css_site.serve_json("v1/scrape", lambda body: (200, {"success": True, "data": {
        "markdown": "", "metadata": {"statusCode": 200, "url": body["url"]}}}))
    page = '<html><body><img src="special.jpg" alt="Botox special"></body></html>'
    rendered = []
    monkeypatch.setattr("scripts.firecrawl_self_hosted_monitor.ego_scrape", lambda url: rendered.append(url) or
                        firecrawl_shaped_result(url, url, "Specials", page, None, "ego"))
    url = "https://test/image"
    config = {"monitors": {"daily": {"targets": [{"urls": [url]}]}}}
    report = run_monitor(config, "daily", api_url=css_site.url("").rstrip("/"), api_key="", state_dir=tmp_path,
                         timeout=5, limit=None, workers=2, scan_images=True,
                         changes={url: {"change_type": "firecrawl_unreachable", "check_id": None}})
    # 拿正文的 ego-lite 兜底只调用一次；可见性证据留到处理时渲染
    assert report["error"] == 0 and rendered == [url]
    assert report["visibility"][0]["visibility_source"] == RENDER_AT_PROCESSING
    [(_, artifact)] = state_docs.items(tmp_path / "evidence")
    assert artifact["raw_response"]["data"]["metadata"]["engine"] == "ego"
    assert len(state_docs.items(tmp_path / "events")) == 1


def test_independent_text_offer_preserves_protected_image_sibling(tmp_path):
    data=writer_state()
    sibling=deepcopy(data['offers'][0]);sibling.update(id=21,offer_raw_text='Other image offer $100')
    data['offers'].append(sibling)
    item=deepcopy(data['items'][0]);item.update(offer_item_id=31,offer_id=21,item_name='Other')
    data['items'].append(item)
    plan={**rest_plan(data),'prepared_at':now()}
    plan['image_policy']={'version':1,'depends_on_images':False,'hold_parent_fields':True}
    receipt=render_pending(plan,{'offer_ids':[21]},tmp_path)
    assert receipt['status']=='pending_sql',receipt
    [sql]=[Path(path).read_text() for path in receipt['sql_paths']]
    # The protected sibling and its item are snapshotted before and compared after the batch.
    assert "v_protected := " in sql and "raise exception 'protected_row_changed'" in sql
    assert "promo_offer_master where id = any('{21}'::bigint[])" in sql
    assert "update public.promo_offer_master set discount_price = 80 where id = 20;" in sql
    assert "where id = 21" not in sql and "offer_item_id = 31" not in sql.split("set constraints all immediate;")[0].split("update public.promo_offer_items")[-1]


def test_404_requires_the_document_response_and_a_saved_rendered_screenshot(tmp_path):
    from utils.monitor_rendered_checks import confirmed_not_found
    shot=tmp_path/'404.png';shot.write_bytes(b'png')
    browser={'http_status':404,'scroll_complete':True,'failures':[],'text':'404 page not found','screenshot_path':str(shot)}
    assert confirmed_not_found(browser)
    for changed in ({'http_status':200},{'text':'Botox special $10/unit. Call (404) 555-0123 to book.','http_status':200},
                    {'screenshot_path':'missing'},{'scroll_complete':False}):
        assert not confirmed_not_found({**browser,**changed})
