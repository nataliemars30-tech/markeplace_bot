"""Уведомление SMM-бота о новом товаре (POST /hook/new_product).

Вызывается из execute_publication после публикации. Никогда не бросает
исключений и не блокирует основной флоу: без SMM_BOT_URL/SMM_HOOK_TOKEN
молча пропускается, ошибки сети пишутся в лог."""

import logging
import os
from typing import Any, Dict

import httpx

logger = logging.getLogger(__name__)


async def notify_smm_bot(payload: Dict[str, Any]) -> None:
    """Отправить данные товара SMM-боту. Таймаут 10 с, ошибки — только в лог."""
    url = os.environ.get("SMM_BOT_URL", "").strip().rstrip("/")
    token = os.environ.get("SMM_HOOK_TOKEN", "").strip()
    if not url or not token:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{url}/hook/new_product", json=payload,
                                  headers={"X-Hook-Token": token})
            if r.status_code == 200:
                logger.info(f"SMM-хук: товар {payload.get('article')} доставлен")
            else:
                logger.warning(f"SMM-хук: HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        logger.warning(f"SMM-хук не удался (не критично): {e}")
