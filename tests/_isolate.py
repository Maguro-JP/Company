"""テストを、この機械に入っている本物の相手から切り離す。

共有の登録簿（services.json）に本物の IDEAMAN などが書いてあると、相手の道具の数を数えるテストが
機械ごとに違う結果になる（IDEAMAN を本物でつないだ機械で 2 件落ちた）。読むだけで効く。
"""
import os
import tempfile

os.environ["MAGURO_SERVICES"] = os.path.join(tempfile.mkdtemp(), "services.json")
