from __future__ import annotations

from typing import Any, Dict, Optional

from utils.schema_contract import CLINIC_SERVICE_SELECT, TABLE_CLINIC_SERVICES
from utils.supabase_rest import SupabaseRestClient

TABLE = TABLE_CLINIC_SERVICES


def fetch_service_row_by_enum(
    client: SupabaseRestClient,
    business_id: int,
    service_name_enum: str,
) -> Optional[Dict[str, Any]]:
    """Find a service by canonical service_name enum."""
    rows = client.fetch_rows(
        TABLE,
        CLINIC_SERVICE_SELECT,
        filters={
            "business_id": f"eq.{business_id}",
            "service_name": f"eq.{service_name_enum}",
        },
        limit=1,
    )
    return rows[0] if rows else None
