"""배포 페이지를 받아 probe-out/ 에 저장(아티팩트로 회수해 로컬 브라우저로 본다)."""
import os

import requests

os.makedirs("probe-out", exist_ok=True)
for p in ("us.html", "kr.html"):
    r = requests.get("https://daily-express-animsam09-star.pages.dev/" + p, timeout=60)
    open(os.path.join("probe-out", p), "wb").write(r.content)
    print(p, r.status_code, len(r.content))
