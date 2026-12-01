"""배포 페이지에서 종목 상세를 열어 캔들 i 번째와 거래량 i 번째의 x 픽셀을 비교."""
import json
import subprocess
import sys

subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright"], check=True)
subprocess.run([sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"],
               check=True, capture_output=True)
from playwright.sync_api import sync_playwright  # noqa: E402

JS = """() => {
  const c = Chart.getChart(document.getElementById('dlg-chart')), v = Chart.getChart(document.getElementById('dlg-vol'));
  if (!c || !v) return {err: 'no chart', c: !!c, v: !!v};
  const ci = c.data.datasets.findIndex(d => d.label === '시종');
  const cm = c.getDatasetMeta(ci).data, vm = v.getDatasetMeta(0).data;
  const out = [];
  const lo = Math.ceil(c.scales.x.min), hi = Math.min(Math.floor(c.scales.x.max), vm.length - 1);
  for (let i = lo; i <= hi; i += Math.max(1, Math.floor((hi - lo) / 8)))
    out.push([i, c.data.labels[i], cm[i] && Math.round(cm[i].x), vm[i] && Math.round(vm[i].x)]);
  return {cmin: c.scales.x.min, cmax: c.scales.x.max, vmin: v.scales.x.min, vmax: v.scales.x.max,
          cArea: c.chartArea, vArea: v.chartArea, n: c.data.labels.length, nv: v.data.labels.length,
          vlen: v.data.datasets[0].data.length, pts: out,
          scales: Object.keys(c.scales), vscales: Object.keys(v.scales)};
}"""

with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": 1300, "height": 900})
    pg.goto("https://daily-express-animsam09-star.pages.dev/us.html", wait_until="load", timeout=90000)
    pg.wait_for_timeout(3000)
    pg.evaluate("""() => { const tr=[...document.querySelectorAll('tr.stk')].find(t=>t.dataset.t==='VLO'); tr && tr.click(); }""")
    pg.wait_for_timeout(2500)
    print("default", json.dumps(pg.evaluate(JS), ensure_ascii=False))
    for label in ("1M", "3M"):
        pg.evaluate(f"""() => {{ const b=[...document.querySelectorAll('#dlg-segs button')].find(x=>x.textContent.trim()==='{label}'); b && b.click(); }}""")
        pg.wait_for_timeout(800)
        print(label, json.dumps(pg.evaluate(JS), ensure_ascii=False))
    b.close()
