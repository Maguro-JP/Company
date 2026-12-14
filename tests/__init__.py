from company import localonly

# 試験のクライアント（TestClient）は Host を testserver で送る。本物のサーバーは、この PC の名前だけを受ける
localonly.LOCAL.add("testserver")
