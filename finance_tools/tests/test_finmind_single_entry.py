"""FinMind 只有一個入口：`finance_tools/utils/finmind.py`。

例外只有財報管線的 `FinMindClient`（`core/api_client.py`，包官方 SDK、自帶額度用盡的例外語意），
它的網址放在 `config.py`。其他程式自己帶 token 打 api.finmindtrade.com 就擋下來。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ALLOWED = {
    ROOT / "finance_tools/utils/finmind.py",
    ROOT / "finance_tools/config.py",
}


def test_only_shared_helper_calls_finmind():
    offenders = []
    for base in ("finance_tools", "etf_Crawler", "Web_Crawler"):
        for p in (ROOT / base).rglob("*.py"):
            if p in ALLOWED or "tests" in p.parts:
                continue
            if "api.finmindtrade.com" in p.read_text(encoding="utf-8"):
                offenders.append(str(p.relative_to(ROOT)))
    assert offenders == [], f"改用 finance_tools/utils/finmind.py 的 finmind_get／fetch_finmind：{offenders}"
