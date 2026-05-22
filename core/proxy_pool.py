"""代理池 - 从数据库读取代理，支持轮询和按区域选取"""
from typing import Optional
from sqlmodel import Session, select
from .db import ProxyModel, engine
import time, threading, random
from datetime import datetime, timezone
import re
import secrets
import string


class ProxyPool:
    def __init__(self):
        self._index = 0
        self._lock = threading.Lock()
        self._issued_proxy_origin: dict[str, str] = {}

    @staticmethod
    def rotate_session_token(url: str) -> str:
        """Rotate `session-xxx_lifetime-yyy` segment for fresh session/IP."""
        raw = str(url or "").strip()
        if not raw or "session-" not in raw or "_lifetime-" not in raw:
            return raw
        pattern = re.compile(r"(session-)([^_@]+)(?=_lifetime-)")

        def _replace(match: re.Match) -> str:
            old = str(match.group(2) or "").strip()
            length = max(len(old), 8)
            alphabet = string.ascii_letters + string.digits
            token = "".join(secrets.choice(alphabet) for _ in range(length))
            return f"{match.group(1)}{token}"

        return pattern.sub(_replace, raw, count=1)

    def _remember_issued_proxy(self, issued_url: str, origin_url: str) -> None:
        issued = str(issued_url or "").strip()
        origin = str(origin_url or "").strip()
        if not issued or not origin or issued == origin:
            return
        with self._lock:
            self._issued_proxy_origin[issued] = origin

    def _resolve_origin_proxy(self, url: str) -> str:
        target = str(url or "").strip()
        if not target:
            return target
        with self._lock:
            origin = self._issued_proxy_origin.pop(target, None)
        return str(origin or target)

    def get_next(self, region: str = "") -> Optional[str]:
        """获取下一个可用代理。

        优先级:
          1. 动态代理 provider（如果已配置且启用）
          2. 静态代理池（数据库中的固定代理列表）
        """
        # 1. 尝试动态代理
        try:
            from core.proxy_providers import get_dynamic_proxy
            dynamic = get_dynamic_proxy()
            if dynamic:
                rotated = self.rotate_session_token(dynamic)
                self._remember_issued_proxy(rotated, dynamic)
                return rotated
        except Exception:
            pass

        # 2. 回退到静态代理池
        with Session(engine) as s:
            q = select(ProxyModel).where(ProxyModel.is_active == True)
            if region:
                q = q.where(ProxyModel.region == region)
            proxies = s.exec(q).all()
            if not proxies:
                return None
            proxies.sort(
                key=lambda p: p.success_count / max(p.success_count + p.fail_count, 1),
                reverse=True
            )
            with self._lock:
                idx = self._index % len(proxies)
                self._index += 1
            origin_url = str(proxies[idx].url or "").strip()
            rotated = self.rotate_session_token(origin_url)
            self._remember_issued_proxy(rotated, origin_url)
            return rotated

    def report_success(self, url: str) -> None:
        target_url = self._resolve_origin_proxy(url)
        with Session(engine) as s:
            p = s.exec(select(ProxyModel).where(ProxyModel.url == target_url)).first()
            if p:
                p.success_count += 1
                p.last_checked = datetime.now(timezone.utc)
                s.add(p)
                s.commit()

    def report_fail(self, url: str) -> None:
        target_url = self._resolve_origin_proxy(url)
        with Session(engine) as s:
            p = s.exec(select(ProxyModel).where(ProxyModel.url == target_url)).first()
            if p:
                p.fail_count += 1
                p.last_checked = datetime.now(timezone.utc)
                # 连续失败超过10次自动禁用
                if p.fail_count > 0 and p.success_count == 0 and p.fail_count >= 5:
                    p.is_active = False
                s.add(p)
                s.commit()

    def check_all(self) -> dict:
        """检测所有代理可用性"""
        import requests
        with Session(engine) as s:
            proxies = s.exec(select(ProxyModel)).all()
        results = {"ok": 0, "fail": 0}
        for p in proxies:
            try:
                r = requests.get("https://httpbin.org/ip",
                                 proxies={"http": p.url, "https": p.url},
                                 timeout=8)
                if r.status_code == 200:
                    self.report_success(p.url)
                    results["ok"] += 1
                    continue
            except Exception:
                pass
            self.report_fail(p.url)
            results["fail"] += 1
        return results


proxy_pool = ProxyPool()
