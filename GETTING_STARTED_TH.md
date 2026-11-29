# เริ่มต้นใช้งาน AIAGENT

## สิ่งที่ต้องทำก่อน

คุณเคยส่ง API key และ secret ในแชตแล้ว ให้เพิกถอนทั้งคู่ใน Binance ทันที และอย่านำชุดนั้นกลับมาใช้ การทดสอบในคู่มือนี้ไม่ต้องใช้ key หรือ secret ใด ๆ

## ใน repository นี้มีอะไร

ตอนนี้เป็น Python library สำหรับ risk state, วงจรชีวิต position และ backtest ออฟไลน์ พร้อม automated tests ไม่ใช่บอทเทรดที่เชื่อม Binance:

- มี `PaperExchange` จำลอง position และ partial/full close ใน SQLite ภายในเครื่อง พร้อมกู้คืน position/fill history หลังเริ่มโปรแกรมใหม่
- มี backtest แบบออฟไลน์จากไฟล์ OHLCV CSV พร้อมค่าธรรมเนียม slippage stop-loss และสรุปผลตอบแทน/drawdown
- มีคำสั่ง backtest ข้อมูลตลาดย้อนหลังจาก Binance public market-data แบบอ่านอย่างเดียว พร้อม scheduled GitHub Actions ที่รันทุกวัน
- ตรวจ entry guards, risk-state persistence, stop threshold และอายุ quote
- เมื่อ close ได้เพียงบางส่วน ระบบคืน position ที่เหลือและหยุดรับ entry ใหม่อย่าง fail-safe
- GitHub Actions รันทดสอบและตรวจ wheel เมื่อมี push หรือ pull request

## รันทดสอบบน Windows PowerShell

เปิด PowerShell ที่โฟลเดอร์ repository แล้วรัน:

```powershell
python -m pip install -e ".[test]"
python -m pytest --strict-config --strict-markers --cov=aiagent --cov-report=term-missing -p no:cacheprovider
```

คำสั่งติดตั้งอาจดาวน์โหลด Python packages จาก package index แต่ไม่ได้เรียก Binance หรือ exchange API ส่วนคำสั่ง pytest ใช้ fake exchange, paper database และไฟล์ชั่วคราวในเครื่องเท่านั้น ตั้งเกณฑ์ coverage ขั้นต่ำไว้ที่ 95%

## รัน backtest จาก CSV ในเครื่อง

เตรียมไฟล์ CSV ที่มี header `timestamp,open,high,low,close,volume` โดย `timestamp` ต้องเป็น ISO-8601 ที่มี timezone เช่น `2026-01-01T00:00:00Z` และแท่งเทียนต้องเรียงเวลาเพิ่มขึ้น จากนั้นรัน:

```powershell
aiagent-backtest .\prices.csv --fast 10 --slow 30 --starting-equity 10000 --position-fraction 0.1 --fee-bps 10 --slippage-bps 5 --stop-loss-fraction 0.02 --trades-out .\trades.csv
```

คำสั่งนี้อ่านไฟล์ในเครื่องเท่านั้น ใช้กลยุทธ์ตัวอย่าง SMA ซึ่งส่งสัญญาณเมื่อแท่งปิดและจำลองคำสั่งที่ราคาเปิดของแท่งถัดไป โดยขนาดสถานะตั้งจากสัดส่วน equity และเปิดได้ครั้งละหนึ่งสถานะ หากทราบช่วงห่างของแท่งแน่นอน ให้เพิ่ม `--expected-interval-seconds 60` สำหรับแท่ง 1 นาที เพื่อให้ปฏิเสธข้อมูลที่มีแท่งขาด/ช่วงเวลาไม่สม่ำเสมอ หาก stop ถูกข้ามด้วย gap จะจำลองการออกที่ราคาเปิด ไม่ใช่ราคาที่ stop ตั้งไว้ ค่า maximum drawdown คำนวณจาก equity ณ ราคาปิดแท่ง; stop ใช้ข้อมูล OHLC ของแท่ง ปรับพารามิเตอร์ให้ตรงกับตลาด/ค่าธรรมเนียมจริงได้ แต่ผลย้อนหลังไม่รับประกันผลในอนาคต

## รันทดสอบตลาดย้อนหลังอัตโนมัติ

ติดตั้ง package แล้วรันได้ด้วย:

```powershell
python -m pip install -e .
aiagent-market-backtest --output-dir .\reports\public-market
```

คำสั่งนี้ดึงแท่งรายวันจาก Binance public Spot API โดยไม่ใช้ key/secret และไม่ส่งคำสั่งซื้อขาย จากนั้นทดสอบ SMA 10/30 แบบ rolling holdout 90 วัน ใช้ 30 แท่งก่อนช่วงทดสอบเพื่อ warm-up แต่ไม่นำมาคิดเป็นการเทรด เปรียบเทียบกับ buy-and-hold ขนาดสถานะเท่ากันและ stress test ค่าธรรมเนียม/slippage 4 เท่า ผลและ CSV ต้นทางถูกเขียนไว้ในโฟลเดอร์ที่ระบุ

GitHub Actions รันงานนี้ทุกวันเวลา 03:17 UTC (10:17 เวลาไทย) และเปิดรันเองได้จากแท็บ Actions; ดาวน์โหลดรายงานและข้อมูลดิบได้จาก artifact ซึ่งเก็บ 90 วัน Workflow จะทำงานตามเวลาเมื่อ merge เข้า default branch และเปิดใช้ Actions ใน repository แล้วเท่านั้น หาก Binance data ใช้ไม่ได้หรือพบแท่งขาด workflow จะล้มเหลวพร้อมแสดงข้อผิดพลาด ไม่ข้ามข้อมูลเงียบ ๆ XAUTUSDT คือ Tether Gold และ PAXGUSDT คือ Pax Gold ไม่ใช่ทอง spot XAU/USDT โดยตรง

ผล backtest เป็นเพียงข้อมูลศึกษา ไม่รับประกันกำไร และไม่จำลอง funding, liquidity, market impact หรือ partial fills

ตรวจสถานะการเปลี่ยนแปลงได้ด้วย:

```powershell
git status --short
git diff --check
```

การเปลี่ยนแปลงยังอยู่ใน working branch; ยังไม่มีการ commit หรือ push หากต้องการให้ GitHub Actions ทำงาน ให้ review diff ก่อน แล้วจึง push branch/เปิด pull request ตามขั้นตอนของทีม

## ข้อจำกัดสำคัญ

- ไม่มี Binance/exchange adapter, live/testnet execution หรือการส่งคำสั่งซื้อขาย; SMA ใน backtest เป็นเพียงตัวอย่าง ไม่ใช่กลยุทธ์พร้อมใช้งานจริง
- `PaperExchange` ใช้ข้อมูลจำลองและ SQLite ในเครื่องเท่านั้น ไม่ดึงราคาและไม่ส่งคำสั่งไปยัง exchange
- Backtest ใช้เฉพาะ CSV ที่ผู้ใช้เตรียม ไม่มีการดาวน์โหลดราคา; หากไม่ระบุช่วงเวลาแท่ง จะไม่สามารถตรวจจับแท่งที่ขาดได้ เปิดได้ครั้งละหนึ่ง position และยังไม่จำลอง funding, margin/liquidation, liquidity, partial fills หรือ market impact จึงไม่ใช่หลักฐานว่ากลยุทธ์ทำกำไร
- stop price ใน core เป็นเพียง local decision threshold ไม่ใช่ protective order ที่ exchange
- core ไม่ค้นหาและไม่ reconcile positions จริง; ระบบที่นำไปต่อยอดต้องทำส่วนนี้อย่างรอบคอบ
- ผล coverage สูงหมายถึงโค้ดส่วนใหญ่ถูกทดสอบ ไม่ได้พิสูจน์ว่าระบบทำกำไรหรือพร้อมใช้เงินจริง

**อย่านำ package นี้ไปใช้เทรดเงินจริงหรือ testnet โดยตรง**; ต้องออกแบบและตรวจสอบ integration, position reconciliation, protective orders และ operational safeguards แยกก่อน
