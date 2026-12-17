// Renders before-after.html to before-after.png (2x for a sharp LinkedIn image).
const path = require('path');
const { chromium } = require('playwright');
(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({viewport: {width: 1200, height: 700}, deviceScaleFactor: 2});
  await p.goto('file://' + path.join(__dirname, 'before-after.html'));
  await p.waitForTimeout(800);
  await p.screenshot({path: path.join(__dirname, 'before-after.png'), fullPage: true});
  await b.close();
})();
