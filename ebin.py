import serial
import time
import requests
import json
import threading

# ================= COM PORTS =================
ARDUINO_PORT = "COM7"  # Arduino
ESP32_PORT = "COM4"    # ESP32

# ================= DATABASE API =================
API_URL = "https://ebinv4-1.onrender.com/api/esp32/sensors/update"
COLLECTION_URL = "https://ebinv4-1.onrender.com/api/esp32/collection/record"

# ================= BIN INFO =================
BIN_ID = "6a0434501db93a2db9057faf"
BIN_TYPE = "Biodegradable"
PORT_ID = "PORT_001"

# ================= GLOBALS =================
current_fill_level = 0
current_weight = 0
last_waste_type = None

# ================= CONNECT TO DEVICES =================
def connect_devices():
    arduino = None
    esp32 = None
    
    try:
        arduino = serial.Serial(ARDUINO_PORT, 9600, timeout=1)
        time.sleep(2)
        print(f"✅ Arduino connected on {ARDUINO_PORT}")
    except Exception as e:
        print(f"❌ Arduino error: {e}")
    
    try:
        esp32 = serial.Serial(ESP32_PORT, 9600, timeout=1)
        time.sleep(2)
        print(f"✅ ESP32 connected on {ESP32_PORT}")
    except Exception as e:
        print(f"❌ ESP32 error: {e}")
    
    return arduino, esp32

# ================= SEND TO DATABASE =================
def send_to_database(fill_level, weight, waste_type=None):
    """Send sensor data to MongoDB via API"""
    try:
        payload = {
            "objectId": BIN_ID,
            "bin_type": BIN_TYPE,
            "bin_level": int(fill_level),
            "weight_kg": weight,
            "location": "Pambayang Dalubhasaan ng Marilao - Building A",
            "sensor_name": "ir_sensor",
            "health_pct": 98,
            "port_id": PORT_ID,
            "port_name": "Solar Charging Station 1",
            "port_status": "available",
            "battery_level": 85
        }
        
        print(f"📤 Sending to database: fill={fill_level}%, weight={weight}kg")
        response = requests.post(API_URL, json=payload, timeout=10)
        
        if response.status_code == 200:
            print(f"✅ Database updated! Response: {response.status_code}")
            return True
        else:
            print(f"⚠️ Database error: {response.status_code}")
            return False
            
    except Exception as e:
        print(f"❌ Cannot reach backend: {e}")
        return False

def record_collection(waste_type, weight):
    """Record waste collection event"""
    try:
        payload = {
            "bin_id": BIN_ID,
            "waste_type": waste_type,
            "weight_kg": weight,
            "status": "completed",
            "collected_at": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        }
        
        print(f"📝 Recording collection: {waste_type}, {weight}kg")
        response = requests.post(COLLECTION_URL, json=payload, timeout=10)
        
        if response.status_code == 200:
            print(f"✅ Collection recorded!")
            return True
        else:
            print(f"⚠️ Collection error: {response.status_code}")
            return False
            
    except Exception as e:
        print(f"❌ Cannot record collection: {e}")
        return False

# ================= SEND TO ESP32 =================
def send_to_esp32(esp32, command):
    """Forward command to ESP32"""
    if esp32:
        try:
            esp32.write(command.encode())
            esp32.flush()
            print(f"  📤 Sent to ESP32: {command}")
            return True
        except Exception as e:
            print(f"  ❌ ESP32 send failed: {e}")
    return False

# ================= PARSE ARDUINO MESSAGES =================
def parse_arduino_message(line, esp32):
    global current_fill_level, current_weight, last_waste_type
    
    print(f"📩 Arduino: {line}")
    
    # Send to ESP32 for forwarding
    if esp32:
        try:
            esp32.write(f"{line}\n".encode())
        except:
            pass
    
    # Parse bin full messages
    if "BIN FULL:BIO" in line:
        print("⚠️ BIO BIN FULL!")
        current_fill_level = 100
        current_weight = 50.0
        send_to_database(100, 50.0)
    
    elif "BIN FULL:NON-BIO" in line:
        print("⚠️ NON-BIO BIN FULL!")
        # For this bin, it's biodegradable, so ignore
    
    elif "BIN FULL:RECYCLE" in line:
        print("⚠️ RECYCLE BIN FULL!")
        # For this bin, it's biodegradable, so ignore
    
    # Parse waste detection
    elif "WASTE:BIO" in line:
        print(f"♻️ BIO waste detected!")
        last_waste_type = "Biodegradable"
        record_collection("Biodegradable", current_weight)
        # Reset fill level after collection
        current_fill_level = 0
        current_weight = 0
        send_to_database(0, 0)
    
    elif "WASTE:RECYCLABLE" in line:
        print(f"♻️ RECYCLABLE waste detected!")
        last_waste_type = "Recyclable"
        record_collection("Recyclable", current_weight)
    
    elif "WASTE:NON-BIO" in line:
        print(f"♻️ NON-BIO waste detected!")
        last_waste_type = "Non-Biodegradable"
        record_collection("Non-Biodegradable", current_weight)
    
    # Parse weight
    elif line.startswith("WEIGHT:"):
        try:
            weight = float(line.split(":")[1])
            current_weight = weight
            # Send weight update to database
            send_to_database(current_fill_level, current_weight)
        except:
            pass
    
    # Parse process done
    elif "PROCESS DONE" in line:
        print("✅ Process completed!")
        # Reset bin level after disposal
        current_fill_level = 0
        current_weight = 0
        send_to_database(0, 0)

# ================= MAIN FUNCTION =================
def main():
    print("=== E-Bin Bridge (Arduino → ESP32 → Database) ===")
    print("=" * 50)
    
    # Connect to devices
    arduino, esp32 = connect_devices()
    
    if not arduino:
        print("❌ Cannot continue without Arduino!")
        return
    
    print("\n🎯 Bridge running!")
    print("Listening to Arduino on COM7")
    print("Forwarding to ESP32 on COM5")
    print("Sending data to MongoDB")
    print("Press Ctrl+C to stop")
    print("=" * 50)
    
    # Send initial status
    send_to_database(0, 0)
    
    try:
        while True:
            if arduino.in_waiting:
                line = arduino.readline().decode('utf-8', errors='ignore').strip()
                if line:
                    parse_arduino_message(line, esp32)
            
            # Check for ESP32 responses
            if esp32 and esp32.in_waiting:
                response = esp32.readline().decode('utf-8', errors='ignore').strip()
                if response:
                    print(f"📩 ESP32: {response}")
            
            time.sleep(0.01)
            
    except KeyboardInterrupt:
        print("\n\n🛑 Bridge stopped")
    finally:
        if arduino:
            arduino.close()
        if esp32:
            esp32.close()
        print("✅ Connections closed")

if __name__ == "__main__":
    main()