# เริ่มต้นใช้งาน AIAGENT

## สิ่งที่ต้องทำก่อน

คุณเคยส่ง API key และ secret ในแชตแล้ว ให้เพิกถอนทั้งคู่ใน Binance ทันที และอย่านำชุดนั้นกลับมาใช้ การทดสอบในคู่มือนี้ไม่ต้องใช้ key หรือ secret ใด ๆ

## ใน repository นี้มีอะไร

ตอนนี้เป็น Python safety core สำหรับจัดการ risk state และวงจรชีวิต position พร้อม automated tests เท่านั้น ไม่ใช่บอทเทรดที่เชื่อม Binance:

- มี `PaperExchange` จำลอง position และ partial/full close ใน SQLite ภายในเครื่อง พร้อมกู้คืน position/fill history หลังเริ่มโปรแกรมใหม่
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

ตรวจสถานะการเปลี่ยนแปลงได้ด้วย:

```powershell
git status --short
git diff --check
```

การเปลี่ยนแปลงยังอยู่ใน working branch; ยังไม่มีการ commit หรือ push หากต้องการให้ GitHub Actions ทำงาน ให้ review diff ก่อน แล้วจึง push branch/เปิด pull request ตามขั้นตอนของทีม

## ข้อจำกัดสำคัญ

- ไม่มี Binance/exchange adapter, strategy, live/testnet execution หรือการส่งคำสั่งซื้อขาย
- `PaperExchange` ใช้ข้อมูลจำลองและ SQLite ในเครื่องเท่านั้น ไม่ดึงราคาและไม่ส่งคำสั่งไปยัง exchange
- stop price ใน core เป็นเพียง local decision threshold ไม่ใช่ protective order ที่ exchange
- core ไม่ค้นหาและไม่ reconcile positions จริง; ระบบที่นำไปต่อยอดต้องทำส่วนนี้อย่างรอบคอบ
- ผล coverage สูงหมายถึงโค้ดส่วนใหญ่ถูกทดสอบ ไม่ได้พิสูจน์ว่าระบบทำกำไรหรือพร้อมใช้เงินจริง

**อย่านำ package นี้ไปใช้เทรดเงินจริงหรือ testnet โดยตรง**; ต้องออกแบบและตรวจสอบ integration, position reconciliation, protective orders และ operational safeguards แยกก่อน
