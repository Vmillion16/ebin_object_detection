# ebin_detection_fixed.py
from ultralytics import YOLO
import cv2
import serial
import time
import requests
import threading
import re
import sys

# ================= CONFIGURATION =================
ARDUINO_PORT = "COM9"
ONNX_PATH = r"C:\Users\DELL\Downloads\ebin\ebin-waste-segregation-\best.onnx"

BASE_URL = "https://ebinv4-1.onrender.com"
EVENTS_URL      = f"{BASE_URL}/api/esp32/events"
COLLECTION_URL  = f"{BASE_URL}/api/esp32/collection/record"
SENSOR_URL      = f"{BASE_URL}/api/esp32/sensors/update"
BINS_URL        = f"{BASE_URL}/api/bins/public/dashboard"

WEIGHT_UPLOAD_INTERVAL = 3      # seconds between live weight uploads
DETECTION_COOLDOWN     = 3      # seconds between detections
CONFIDENCE_THRESHOLD   = 0.55
FILL_INCREMENT         = 10     # % per detection

# ================= INITIALIZATION =================
print("="*60)
print("🔄 E-BIN WASTE SEGREGATION SYSTEM")
print("="*60)

print("\n📦 Loading YOLO model...")
try:
    model = YOLO(ONNX_PATH, task="detect")
    print("✅ Model loaded successfully!")
except Exception as e:
    print(f"❌ Failed to load model: {e}")
    sys.exit(1)

print("\n📋 Model recognizes these classes:")
for idx, name in model.names.items():
    print(f"   {idx}: {name}")

print(f"\n🔌 Connecting to Arduino on {ARDUINO_PORT}...")
try:
    arduino = serial.Serial(ARDUINO_PORT, 9600, timeout=2)
    time.sleep(2)
    print(f"✅ Arduino connected on {ARDUINO_PORT}")
    arduino.write(b"STATUS\n")
    time.sleep(0.5)
    if arduino.in_waiting:
        response = arduino.readline().decode().strip()
        print(f"📩 Arduino response: {response}")
except Exception as e:
    print(f"❌ Arduino connection error: {e}")
    sys.exit(1)

print("\n📷 Opening camera...")
cap = cv2.VideoCapture(0)
if not cap.isOpened():
    print("Trying camera index 1...")
    cap = cv2.VideoCapture(1)
    if not cap.isOpened():
        print("❌ No camera found!")
        sys.exit(1)
print("✅ Camera ready!")

# ================= GLOBAL STATE =================
latest_weight_kg   = 0.0
weight_lock        = threading.Lock()   # thread-safe weight reads/writes

fill_levels = {
    "recyclable":        0,
    "biodegradable":     0,
    "non_biodegradable": 0,
}

bin_type_map = {
    "Recyclable":        "recyclable",
    "Biodegradable":     "biodegradable",
    "Non-Biodegradable": "non_biodegradable",
}

# ================= LOAD FILL LEVELS =================
def load_fill_levels_from_db():
    global fill_levels
    try:
        res = requests.get(BINS_URL, timeout=5)
        if res.ok:
            data = res.json()
            for bin in data.get("bins", []):
                btype  = bin.get("bin_type", "")
                flevel = bin.get("fill_level") or bin.get("fillLevel") or 0
                if btype == "Recyclable":
                    fill_levels["recyclable"] = flevel
                elif btype == "Biodegradable":
                    fill_levels["biodegradable"] = flevel
                elif btype == "Non-Biodegradable":
                    fill_levels["non_biodegradable"] = flevel
            print(f"✅ Fill levels loaded: {fill_levels}")
        else:
            print(f"⚠️  DB fill levels unavailable (status {res.status_code}), starting from 0")
    except Exception as e:
        print(f"⚠️  Could not load fill levels: {e}, starting from 0")

load_fill_levels_from_db()

def get_current_fill_level(bin_type_key):
    fill_levels[bin_type_key] = min(fill_levels[bin_type_key] + FILL_INCREMENT, 100)
    return fill_levels[bin_type_key]

# ================= SERIAL READER =================
def read_serial_lines():
    """
    Drains the Arduino serial buffer every frame.

    Arduino sends weight lines in this format:
        RAW:-12345 DIFF:234 KG:0.456 CAL:-15000
    We use regex to find KG: anywhere in the line.

    Also handles:
        BIN_FULL:xxx     → marks bin as 100% full in MongoDB
        METAL_DETECTED   → logs a recyclable event
    """
    global latest_weight_kg
    other_lines = []

    while arduino.in_waiting:
        try:
            line = arduino.readline().decode('utf-8', errors='ignore').strip()
            if not line:
                continue

            # ── Weight line (Arduino format: "RAW:x DIFF:x KG:x.xx CAL:x") ──
            kg_match = re.search(r"KG:([-\d.]+)", line)
            if kg_match:
                try:
                    value = float(kg_match.group(1))
                    value = 0.0 if -0.005 < value < 0.005 else abs(value)
                    with weight_lock:
                        latest_weight_kg = round(value, 2)
                    print(f"  ⚖️  Load cell: {latest_weight_kg} kg")
                except ValueError:
                    pass
                continue   # fully handled

            # ── Bin full (IR sensor) ──
            if line.startswith("BIN_FULL:"):
                bin_part = line.split(":")[1].strip().upper()
                bin_map = {
                    "NONBIO":  ("non_biodegradable", "Non-Biodegradable"),
                    "BIO":     ("biodegradable",     "Biodegradable"),
                    "RECYCLE": ("recyclable",         "Recyclable"),
                }
                if bin_part in bin_map:
                    key, label = bin_map[bin_part]
                    print(f"  🚨 BIN FULL — IR sensor: {label}")
                    with weight_lock:
                        w = latest_weight_kg
                    def _mark_full(k, l, wt):
                        try:
                            requests.post(SENSOR_URL, json={
                                "bin_type":  k,
                                "bin_level": 100,
                                "weight_kg": wt
                            }, timeout=5)
                            fill_levels[k] = 100
                            print(f"  📡 MongoDB: {l} = 100% FULL")
                        except Exception as e:
                            print(f"  ⚠️  Failed to mark bin full: {e}")
                    threading.Thread(target=_mark_full, args=(key, label, w), daemon=True).start()

            # ── Metal detected (proximity sensor) ──
            elif line == "METAL_DETECTED":
                print("  🔩 Metal detected → logging as Recyclable")
                with weight_lock:
                    w = latest_weight_kg
                def _metal_event(wt):
                    try:
                        requests.post(EVENTS_URL, json={
                            "waste_type": "Recyclable",
                            "weight_kg":  wt,
                            "event_type": "metal_detection",
                            "device_id":  "ARDUINO_PROXIMITY",
                            "confidence": 1.0
                        }, timeout=5)
                        new_fill = get_current_fill_level("recyclable")
                        requests.post(SENSOR_URL, json={
                            "bin_type":  "recyclable",
                            "bin_level": new_fill,
                            "weight_kg": wt
                        }, timeout=5)
                        print(f"  📡 Metal event logged | Recycle fill: {new_fill}%")
                    except Exception as e:
                        print(f"  ⚠️  Metal event failed: {e}")
                threading.Thread(target=_metal_event, args=(w,), daemon=True).start()

            else:
                other_lines.append(line)

        except Exception:
            pass

    return other_lines

# ================= LIVE WEIGHT UPLOAD (independent of detection) =================
def upload_weight_to_db(kg, fill):
    """
    Sends the latest load cell reading to MongoDB every WEIGHT_UPLOAD_INTERVAL
    seconds — completely independent of waste detection.
    This is what keeps your web dashboard weight live at all times.
    """
    try:
        requests.post(SENSOR_URL, json={
            "bin_type":  "recyclable",
            "bin_level": fill,
            "weight_kg": kg
        }, timeout=3)
        print(f"  📡 Live weight sent to DB: {kg} kg")
    except Exception as e:
        print(f"  ⚠️  Live weight upload failed: {e}")

# ================= DATABASE (on detection) =================
def send_to_database(waste_type, confidence):
    with weight_lock:
        weight_to_send = latest_weight_kg
    bin_type_key = bin_type_map.get(waste_type, "non_biodegradable")

    def _send():
        try:
            # 1️⃣ Log detection event
            r1 = requests.post(EVENTS_URL, json={
                "waste_type":  waste_type,
                "weight_kg":   weight_to_send,
                "event_type":  f"{waste_type.lower().replace('-','_').replace(' ','_')}_detection",
                "device_id":   "PC_DETECTION",
                "confidence":  confidence
            }, timeout=5)
            print(f"  📡 Event: {r1.status_code} | {waste_type} | {weight_to_send} kg")

            # 2️⃣ Record collection
            r2 = requests.post(COLLECTION_URL, json={
                "waste_type": waste_type,
                "weight_kg":  weight_to_send,
                "source":     "camera_detection"
            }, timeout=5)
            print(f"  📡 Collection: {r2.status_code}")

            # 3️⃣ Update fill level
            new_fill = get_current_fill_level(bin_type_key)
            r3 = requests.post(SENSOR_URL, json={
                "bin_type":  bin_type_key,
                "bin_level": new_fill,
                "weight_kg": weight_to_send
            }, timeout=5)
            print(f"  📡 Fill: {r3.status_code} | {bin_type_key} = {new_fill}%")
            print(f"  ✅ Done — {waste_type} | {weight_to_send} kg | {new_fill}%")

        except Exception as e:
            print(f"  ⚠️  Database error: {e}")

    threading.Thread(target=_send, daemon=True).start()

# ================= ARDUINO COMMAND =================
def send_to_arduino(command_char, waste_type):
    try:
        arduino.write(f"{command_char}\n".encode())
        arduino.flush()
        print(f"  📤 Sent to Arduino: '{command_char}' ({waste_type})")
        time.sleep(0.5)
        for r in read_serial_lines():
            if r:
                print(f"  📩 Arduino: {r}")
        return True
    except Exception as e:
        print(f"  ❌ Arduino send error: {e}")
        return False

# ================= LABEL MAPPER =================
def get_waste_type_from_label(label):
    label_lower = label.lower()
    if "non" in label_lower:
        return 'N', "Non-Biodegradable", (0, 0, 255)
    elif "recyclable" in label_lower:
        return 'R', "Recyclable", (0, 255, 255)
    elif "bio" in label_lower:
        return 'B', "Biodegradable", (0, 255, 0)
    else:
        return 'N', f"Unknown ({label})", (255, 255, 255)

# ================= DETECTION LOOP =================
object_sent           = False
last_detection_time   = 0
last_weight_upload    = 0
frame_count           = 0
total_detections      = 0

print("\n🎯 Detection loop started. Press 'q' to quit.\n")

while True:
    ret, frame = cap.read()
    if not ret:
        print("⚠️  Failed to grab frame")
        break

    frame_count += 1

    # ── 1. Always drain serial (keeps weight fresh every frame) ──
    read_serial_lines()

    # ── 2. Live weight upload — every WEIGHT_UPLOAD_INTERVAL seconds ──
    #       Completely independent of detection.
    #       This is what shows real-time load cell data on your web dashboard.
    now = time.time()
    if now - last_weight_upload >= WEIGHT_UPLOAD_INTERVAL:
        last_weight_upload = now
        with weight_lock:
            w = latest_weight_kg
        threading.Thread(
            target=upload_weight_to_db,
            args=(w, fill_levels["recyclable"]),
            daemon=True
        ).start()

    # ── 3. Object detection (every other frame to save CPU) ──
    if frame_count % 2 == 0:
        results   = model(frame, imgsz=320, verbose=False)
        annotated = results[0].plot()

        detected       = False
        best_detection = None

        for box in results[0].boxes:
            conf  = float(box.conf[0])
            label = model.names[int(box.cls[0])]
            if conf > CONFIDENCE_THRESHOLD:
                detected = True
                if not best_detection or conf > best_detection[1]:
                    best_detection = (box, conf, label)

        if detected and best_detection and not object_sent:
            if now - last_detection_time >= DETECTION_COOLDOWN:
                box, conf, label = best_detection
                command_char, waste_type, color = get_waste_type_from_label(label)

                with weight_lock:
                    w = latest_weight_kg

                print(f"\n{'='*50}")
                print(f"🔍 DETECTION CONFIRMED!")
                print(f"   Waste Type : {waste_type}")
                print(f"   Confidence : {conf:.2%}")
                print(f"   Weight     : {w} kg")
                print(f"   Command    : '{command_char}'")
                print(f"{'='*50}")

                if send_to_arduino(command_char, waste_type):
                    total_detections   += 1
                    object_sent         = True
                    last_detection_time = now
                    send_to_database(waste_type, conf)   # non-blocking

                    x1, y1, x2, y2 = [int(c) for c in box.xyxy[0].tolist()]
                    cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 3)
                    cv2.putText(annotated, f"{waste_type} ({conf:.0%}) | {w}kg",
                                (x1, y1-10), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)

        elif not detected and object_sent:
            print("👋 Object cleared — ready for next detection")
            object_sent = False

        if best_detection and not object_sent:
            box, conf, label = best_detection
            _, _, color = get_waste_type_from_label(label)
            x1, y1, x2, y2 = [int(c) for c in box.xyxy[0].tolist()]
            cv2.rectangle(annotated, (x1, y1), (x2, y2), color, 2)

    else:
        annotated = frame

    # ── HUD overlay ──
    with weight_lock:
        w_display = latest_weight_kg

    status_color = (0, 255, 0) if not object_sent else (0, 165, 255)
    status_text  = "READY" if not object_sent else "PROCESSING..."

    cv2.putText(annotated, f"E-Bin — {status_text}",
                (10, 30),  cv2.FONT_HERSHEY_SIMPLEX, 0.7, status_color, 2)
    cv2.putText(annotated, f"Detections: {total_detections}",
                (10, 58),  cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255,255,255), 1)
    cv2.putText(annotated, f"Weight: {w_display} kg  [LIVE]",
                (10, 80),  cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0,255,255), 1)
    cv2.putText(annotated,
                f"Fill  R:{fill_levels['recyclable']}%  B:{fill_levels['biodegradable']}%  N:{fill_levels['non_biodegradable']}%",
                (10, 102), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (200,200,200), 1)
    cv2.putText(annotated, "q=quit  r=reset",
                (10, 122), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (200,200,200), 1)

    cv2.imshow("E-Bin Waste Segregation", annotated)

    key = cv2.waitKey(1) & 0xFF
    if key == ord('q'):
        print("\n🛑 Shutting down...")
        break
    elif key == ord('r'):
        object_sent      = False
        total_detections = 0
        print("🔄 Detection state reset.")

# ================= CLEANUP =================
print("\n" + "="*60)
cap.release()
cv2.destroyAllWindows()
arduino.close()
print(f"📊 Final — Detections: {total_detections}")
print(f"   R:{fill_levels['recyclable']}%  B:{fill_levels['biodegradable']}%  N:{fill_levels['non_biodegradable']}%")
print("✅ System stopped.")
print("="*60)