# เริ่มใช้งาน — เก็บ dataset ด้วย record.py

คู่มือสั้นสำหรับวันเก็บข้อมูล รายละเอียดทั้งหมดอยู่ใน `README.md`

| | |
|---|---|
| โฟลเดอร์บนคอม | `D:\Term2_69\Final-Project\record-dataset` |
| Pi | `ssh fallwatch-gw@fallwatch-gw.local` (Pi Zero 2 W รับได้แค่ Wi-Fi 2.4 GHz) |
| หน้าเว็บบนคอม | http://127.0.0.1:8765/ |
| มือถือ | `http://<IP ของคอม>:8765/m` (PIN ดูใน `config.toml`) |
| ข้อมูลที่เก็บ | `G:\My Drive\Final-Project\dataset\<วันที่>` |

มี 2 โหมด เลือกได้จากปุ่ม **แหล่งข้อมูล CSI** บนหน้าเว็บ (สลับได้เฉพาะตอนไม่ได้บันทึก):

```
USB Serial:    Tx ~~อากาศ~~> Rx ──USB──> คอม (record.py)
Raspberry Pi:  Tx ~~อากาศ~~> Rx ──USB──> Pi (pi_sender.py) ──Wi-Fi UDP 5005──> คอม (record.py)
```

---

## 1. ตั้งค่าครั้งแรก (ทำครั้งเดียว)

### คอม — เปิด Firewall ให้รับ UDP 5005

เปิด **PowerShell แบบ Run as administrator**:

```powershell
New-NetFirewallRule -DisplayName "udp-test CSI 5005" -Direction Inbound -Protocol UDP -LocalPort 5005 -Action Allow -Profile Private
```

เครือข่ายที่คอมต่อต้องเป็นแบบ **Private** (Settings → Network → Wi-Fi → Network profile type)

### Pi — คัดลอกโปรแกรมและติดตั้ง

บนคอม (ทำซ้ำทุกครั้งที่แก้ `csi_udp.py` หรือ `pi_sender.py`):

```powershell
ssh fallwatch-gw@fallwatch-gw.local "mkdir -p ~/udp-test"
scp D:\Term2_69\Final-Project\udp-test\csi_udp.py D:\Term2_69\Final-Project\udp-test\pi_sender.py fallwatch-gw@fallwatch-gw.local:~/udp-test/
```

บน Pi:

```bash
sudo apt install -y python3-serial tmux
cd ~/udp-test && python3 -c "import serial, csi_udp"     # ไม่มีข้อความ = พร้อม
```

---

## 2. เพิ่ม Wi-Fi ให้ Pi

Raspberry Pi OS รุ่นใหม่ (Bookworm ขึ้นไป) ใช้ NetworkManager (`nmcli`) เช็กได้ด้วย `nmcli --version`
ถ้าขึ้น `command not found` ให้ใช้ `sudo raspi-config` → **System Options** → **Wireless LAN** แทน

> **Wi-Fi ของ Pi ต้องอยู่ช่อง 1 หรือ 11** เพราะ CSI ของ Tx/Rx ใช้ช่อง 6 ถ้าอยู่ช่อง 6 จะรบกวนกันและเฟรมหาย
> ช่องถูกกำหนดที่เราเตอร์/hotspot ไม่ใช่ที่ Pi ให้ตั้งที่เราเตอร์หรือ hotspot ก่อน

### ดู Wi-Fi รอบตัว และช่องที่ใช้

```bash
sudo nmcli dev wifi rescan
nmcli -f IN-USE,SSID,CHAN,SIGNAL,SECURITY dev wifi list
```

`*` ในคอลัมน์ `IN-USE` คือวงที่ต่ออยู่ตอนนี้ ดูคอลัมน์ `CHAN` ว่าเป็น 1 หรือ 11

### ต่อ Wi-Fi ที่อยู่ในระยะตอนนี้ (บันทึกไว้ต่ออัตโนมัติครั้งหน้า)

```bash
sudo nmcli dev wifi connect "ชื่อ Wi-Fi" password "รหัสผ่าน"
```

Wi-Fi ที่ซ่อนชื่อ: เติม `hidden yes` ท้ายคำสั่ง

> **ถ้าสั่งผ่าน SSH ทาง Wi-Fi:** Pi จะย้ายไปวงใหม่ทันทีและ SSH หลุด ถ้าไม่อยากหลุด ให้ใช้วิธีถัดไป (เพิ่มไว้ก่อน แล้วต่อเองตอนย้ายที่)

### เพิ่ม Wi-Fi ล่วงหน้า (ยังไม่อยู่ในระยะก็ได้ เช่น hotspot มือถือ)

```bash
sudo nmcli con add type wifi ifname wlan0 con-name "hotspot" ssid "ชื่อ Wi-Fi" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "รหัสผ่าน"
```

`con-name` คือชื่อเรียกในเครื่อง ตั้งเองได้ (เช่น `home`, `hotspot`, `lab`)

#### Wi-Fi ที่ใช้ในโปรเจกต์

**The Green Place 4#5 2G** (ชื่อ Wi-Fi มีเว้นวรรคและ `#` ต้องมีเครื่องหมายคำพูดครอบ):

```bash
sudo nmcli con add type wifi ifname wlan0 con-name "green-place" \
  ssid "The Green Place 4#5 2G" \
  wifi-sec.key-mgmt wpa-psk wifi-sec.psk "111greensix"
```

แค่บันทึกไว้ Pi ยังต่อวงเดิมอยู่ (SSH ไม่หลุด) เมื่อไปถึงที่ที่มีวงนี้และไม่มีวงเดิม Pi จะต่อเอง
ถ้าไม่ต่อเอง: `sudo nmcli con up green-place` · พิมพ์ผิด: `sudo nmcli con delete green-place` แล้วเพิ่มใหม่
ไปถึงแล้วเช็กช่องของวงนี้ (ต้องไม่ใช่ 6) และตั้งวงนี้บนคอมเป็น **Private**

### เลือกว่าให้ต่อวงไหนก่อน (เลขมาก = ต่อก่อน)

```bash
sudo nmcli con modify "hotspot" connection.autoconnect-priority 20
sudo nmcli con modify "home" connection.autoconnect-priority 10
```

### คำสั่งอื่น

```bash
nmcli con show                       # Wi-Fi ที่บันทึกไว้ทั้งหมด
nmcli -t -f NAME,DEVICE con show --active   # วงที่ใช้อยู่ตอนนี้
sudo nmcli con up "hotspot"          # สลับไปวงนี้เดี๋ยวนี้ (SSH จะหลุดถ้าเปลี่ยนวง)
sudo nmcli con delete "ชื่อ"           # ลบวงที่ไม่ใช้
hostname -I                          # IP ของ Pi
```

ถ้าหา Pi ไม่เจอหลังเปลี่ยนวง: ให้คอมต่อวงเดียวกับ Pi แล้วลอง `ssh fallwatch-gw@fallwatch-gw.local` อีกครั้ง
(hotspot มือถือบางรุ่นไม่ส่งชื่อ `.local` ให้ ต้องดู IP ของ Pi จากหน้ารายชื่ออุปกรณ์ของ hotspot แทน)

---

## 3. วันเก็บข้อมูล — โหมด USB Serial (ไม่ใช้ Pi)

1. เสียบ Rx เข้าคอมด้วย USB เปิด Tx ด้วย power bank ห่าง Rx 2–4 ม.
2. บนคอม:
   ```powershell
   cd D:\Term2_69\Final-Project\record-dataset
   py -3 record.py --source serial
   ```
3. เปิดหน้าเว็บ (เบราว์เซอร์เปิดเอง) รอจนแถบด้านบนเป็นสีเขียว แล้วบันทึกตามขั้นตอนปกติ

---

## 4. วันเก็บข้อมูล — โหมด Raspberry Pi

1. เสียบ Rx เข้า Pi ด้วย USB เปิด Pi รอ ~1 นาที เปิด Tx ด้วย power bank ห่าง Rx 2–4 ม.
2. ให้คอมกับ Pi ต่อ Wi-Fi วงเดียวกัน (ช่อง 1 หรือ 11)
3. **ดู IP ของคอม:** `ipconfig` → หัวข้อ Wi-Fi → `IPv4 Address` (บน hotspot อาจเปลี่ยนทุกครั้งที่ต่อใหม่)
4. **คอมก่อน:**
   ```powershell
   cd D:\Term2_69\Final-Project\record-dataset
   py -3 record.py --source udp
   ```
5. **แล้ว Pi:**
   ```powershell
   ssh fallwatch-gw@fallwatch-gw.local
   ```
   ```bash
   ls /dev/ttyUSB*                     # ต้องเห็น /dev/ttyUSB0
   tmux new -s udp
   python3 ~/udp-test/pi_sender.py --server <IP ของคอม>
   ```
   แล้วกด `Ctrl+B` ปล่อย แล้วกด `D` เพื่อออกจาก tmux โดยโปรแกรมยังทำงานต่อ ปิด SSH ได้
6. บนหน้าเว็บปุ่ม **Raspberry Pi** ต้องขึ้น IP ของ Pi และอัตราเฟรมประมาณ 100 Hz
7. ถ้าย้ายไปเก็บในห้องน้ำ เอาแค่ Pi + Rx + Tx เข้าไป คอมอยู่ข้างนอกได้ ใช้มือถือกดบันทึก

### tmux ที่ใช้บ่อย

| ทำอะไร | คำสั่ง |
|---|---|
| สร้างหน้าต่างใหม่ | `tmux new -s udp` |
| ออกโดยไม่หยุดโปรแกรม | `Ctrl+B` แล้ว `D` |
| กลับเข้าไปดู | `tmux attach -t udp` (หรือ `tmux a`) |
| ดูว่ามีหน้าต่างไหนค้างอยู่ | `tmux ls` |
| หยุด `pi_sender.py` | เข้า tmux แล้ว `Ctrl+C` |
| ปิดหน้าต่างทิ้ง | `tmux kill-session -t udp` |

ขึ้น `duplicate session: udp` = มีอยู่แล้ว ใช้ `tmux attach -t udp`

---

## 5. เลิกเก็บข้อมูล

1. คอม: หน้าต่างที่รัน `record.py` กด `Ctrl+C`
2. Pi: `tmux attach -t udp` → `Ctrl+C` → แล้วปิดเครื่องก่อนถอดปลั๊กทุกครั้ง:
   ```bash
   sudo shutdown -h now
   ```
   รอไฟเขียวบน Pi ดับ (~10 วินาที) แล้วค่อยถอดปลั๊ก

---

## 6. ทดสอบหน้าเว็บโดยไม่มี Pi

เปิด `record.py` ไว้ แล้วเปิด PowerShell อีกหน้าต่าง:

```powershell
cd D:\Term2_69\Final-Project\record-dataset
py -3 tools/replay_udp.py ..\udp-test\runs\20261201-235126.bin --loop
```

กดปุ่ม **Raspberry Pi** บนหน้าเว็บ จะเห็นข้อมูลไหลเข้า หยุดด้วย `Ctrl+C`

- ท่าที่บันทึกระหว่างนี้ลงโฟลเดอร์ dataset จริง หาได้จาก `"gateway": {"ip": "127.0.0.1"}` ในไฟล์ `.json` แล้วลบทิ้ง
- ปิดตัวนี้ก่อนใช้ Pi จริง ไม่อย่างนั้นปุ่ม Pi จะขึ้น "มีเครื่องอื่นส่งมาที่ UDP 5005"

---

## 7. แก้ปัญหาที่เจอบ่อย

| อาการ | ทำอะไร |
|---|---|
| ปุ่ม Raspberry Pi ขึ้น "ไม่มีข้อมูลจาก Pi" | เช็กว่า `pi_sender.py` รันอยู่ (`tmux attach -t udp`), `--server` เป็น IP ของคอมตอนนี้, Firewall เปิดแล้ว, คอมกับ Pi อยู่วงเดียวกัน |
| "UDP 5005 ถูกใช้อยู่" | มีโปรแกรมอื่นจองพอร์ตอยู่ (`csi_viewer.py`, `pc_receiver.py` หรือ `record.py` อีกตัว) ปิดตัวนั้นก่อน |
| `csi_viewer.py` / `pc_receiver.py` เปิด UDP 5005 ไม่ได้ | `record.py` จองไว้ตลอดแม้อยู่โหมด USB ปิด `record.py` ก่อน |
| หาย Pi→คอม สูง | Pi ไกลเราเตอร์/hotspot เกินไป หรือ Wi-Fi อยู่ช่อง 6 (ดูหัวข้อ 2) |
| "ไม่เจอบอร์ด Rx" (โหมด USB) | เสียบ USB ใหม่ หรือดูพอร์ตด้วย `py -3 record.py --list-ports` แล้วใช้ `--port COMx` |
| `pi_sender.py` เปิด `/dev/ttyUSB0` ไม่ได้ | `ls /dev/ttyUSB*` ดูชื่อจริง แล้วใส่ `--serial /dev/ttyUSB1` |
| ssh ถามรหัสผ่าน | พิมพ์รหัสของผู้ใช้ `fallwatch-gw` บน Pi |
