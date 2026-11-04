"""看交互台账：它试过什么、成过什么、在哪反复失败。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))
import ledger  # noqa: E402

if __name__ == "__main__":
    rows = ledger.load()
    print(f"台账：{len(rows)} 条交互\n")
    print(ledger.summary(20))
