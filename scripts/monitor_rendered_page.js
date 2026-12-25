// Deterministic DOM visibility scanner, evaluated in each rendered frame.
(async function(options) {
  const visible = el => {
    for (let p = el; p; p = p.parentElement || p.getRootNode().host) {
      const s = getComputedStyle(p);
      if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0 || p.hidden) return false;
    }
    return [...el.getClientRects()].some(r => r.width > 0 && r.height > 0 && r.right > 0 &&
      r.left < document.documentElement.clientWidth && r.bottom > 0 && r.top < document.documentElement.scrollHeight);
  };
  const roots = [document.body];
  for(let index=0;index<roots.length;index++) {
    for(const el of roots[index].querySelectorAll('*')) if(el.shadowRoot) roots.push(el.shadowRoot);
  }
  // 遮罩的选择与判定只在这里定义：固定定位、面积超过视口 35%、z-index>0 的可见元素
  const overlayElements = () => roots.flatMap(root=>[...root.querySelectorAll('*')]).filter(visible).filter(el=>{
    const s=getComputedStyle(el),r=el.getBoundingClientRect();
    return s.position==='fixed' && r.width*r.height>innerWidth*innerHeight*.35 && Number(s.zIndex)>0;});
  // hideOverlays：先记录遮罩文字，再隐藏遮罩并解除弹窗对滚动的锁定，等待重排后按隐藏后的页面扫描
  const overlays_hidden = [];
  if (options && options.hideOverlays) {
    for(const el of overlayElements()) {
      overlays_hidden.push({text:(el.innerText||el.textContent||'').trim().slice(0,200)});
      el.style.setProperty('visibility','hidden','important');
    }
    for(const el of [document.documentElement, document.body]) el.style.setProperty('overflow','auto','important');
    await new Promise(r=>setTimeout(r,300));
  }
  // 滚动结束时文档和懒加载图片可能还在加载。共用等待上限，超时后仍按实际状态判定。
  const deadline = performance.now() + 5000;
  while (performance.now() < deadline && (document.readyState !== 'complete' ||
    roots.some(root => [...root.querySelectorAll('img')].some(el => !el.complete && visible(el))))) {
    await new Promise(r => setTimeout(r, 100));
  }
  const text = [];
  for(const root of roots) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const n = walker.currentNode;
    if (n.parentElement && !['SCRIPT','STYLE','NOSCRIPT'].includes(n.parentElement.tagName) && visible(n.parentElement)) {
      const value = n.textContent.trim(); if (value) text.push(value);
    }
  }
  }
  const elements = roots.flatMap(root=>[...root.querySelectorAll('*')]);
  const bounds = el => {const r=el.getBoundingClientRect();return {x:r.x+scrollX,y:r.y+scrollY,width:r.width,height:r.height};};
  const images = elements.filter(el=>el.tagName==='IMG').filter(visible)
    .map(el => ({src:el.currentSrc || el.src,alt:el.alt,title:el.title,loaded:el.complete && el.naturalWidth > 0,
      bounds:bounds(el),natural_width:el.naturalWidth,natural_height:el.naturalHeight}));
  const regions=images.map(i=>({kind:'image',src:i.src,...i.bounds}));
  const backgroundUrls=new Set();
  let generated_content=false;
  for(const el of elements.filter(visible)) {
    for(const pseudo of [null,'::before','::after']) {
      const style=getComputedStyle(el,pseudo);
      for(const match of style.backgroundImage.matchAll(/url\(["']?(.*?)["']?\)/g)) {
        try {backgroundUrls.add(new URL(match[1],document.baseURI).href);} catch(e) {backgroundUrls.add('unresolved_background');}
        regions.push({kind:'background',src:match[1],...bounds(el)});
      }
      if(pseudo && !['none','normal','""',"''"].includes(style.content)) {
        generated_content=true;regions.push({kind:'generated',...bounds(el)});
      }
    }
  }
  // 背景图共用解码时间，避免逐张等待累积超过 CDP 求值时限。
  const backgrounds=await Promise.all([...backgroundUrls].map(async src => {
    const image=new Image();image.src=src;
    let decoded=false;
    try {decoded=await Promise.race([image.decode().then(()=>true),new Promise(r=>setTimeout(()=>r(false),2000))]);} catch(e) {}
    return {src,decoded};
  }));
  // Text is read from the whole DOM, so clipped containers need no review. A custom element with
  // no light-DOM text may render through a closed shadow root we cannot read.
  const unreviewed_regions = elements.filter(visible).filter(el=>
    el!==document.body && el!==document.documentElement && el.tagName.includes('-') && !el.shadowRoot
    && !el.textContent.trim() && !el.querySelector('img,video,canvas')).length;
  const canvases=elements.filter(el=>el.tagName==='CANVAS').filter(visible);
  regions.push(...canvases.map(el=>({kind:'canvas',...bounds(el)})));
  const obscured=overlayElements().length>0;
  return {text:text.join('\n'), images, backgrounds, regions, obscured, overlays_hidden, generated_content,unreviewed_regions,canvas: canvases.length,
    height:document.documentElement.scrollHeight, ready:document.readyState === 'complete'};
})
