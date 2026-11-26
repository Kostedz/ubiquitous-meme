
import asyncio
import json
import threading
from datetime import datetime
from pathlib import Path

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError
from flask import Flask, jsonify, redirect, render_template_string, request, url_for


# ============================================================
# Configuration
# ============================================================

DEVICE_NAME = "PascalESP32"

SERVICE_UUID = "a2305360-b991-417e-990e-7d5b053c989d"
CHARACTERISTIC_UUID = "5a1a970b-4984-45c2-8514-e96aa7f959a8"

HEARTBEAT_INTERVAL = 2

DB_PATH = Path(__file__).with_name("users.json")
HISTORY_PATH = Path(__file__).with_name("history.json")

app = Flask(__name__)

db_lock = threading.Lock()
history_lock = threading.Lock()
display_lock = threading.Lock()

latest_entry = "Waiting for keypad entry..."
ble_status = "BLE client not connected"

ble_loop = None


# ============================================================
# User Database
# ============================================================

def load_users():
    with db_lock:
        if not DB_PATH.exists():
            DB_PATH.write_text(
                json.dumps({"users": []}, indent=2),
                encoding="utf-8"
            )

        content = DB_PATH.read_text(encoding="utf-8").strip()

        if not content:
            DB_PATH.write_text(
                json.dumps({"users": []}, indent=2),
                encoding="utf-8"
            )
            return []

        try:
            data = json.loads(content)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"Invalid users.json file: {error}"
            ) from error

        if not isinstance(data, dict):
            raise ValueError("users.json must contain a JSON object.")

        users = data.get("users", [])

        if not isinstance(users, list):
            raise ValueError("'users' must be a list.")

        return users


def save_users(users):
    with db_lock:
        temporary_path = DB_PATH.with_suffix(".tmp")

        temporary_path.write_text(
            json.dumps({"users": users}, indent=2),
            encoding="utf-8"
        )

        temporary_path.replace(DB_PATH)


# ============================================================
# Attempt History
# ============================================================

def load_history():
    with history_lock:
        if not HISTORY_PATH.exists():
            HISTORY_PATH.write_text(
                json.dumps({"attempts": []}, indent=2),
                encoding="utf-8"
            )

        content = HISTORY_PATH.read_text(
            encoding="utf-8"
        ).strip()

        if not content:
            return []

        try:
            data = json.loads(content)
        except json.JSONDecodeError as error:
            print(
                f"[HISTORY] Invalid history.json: {error}",
                flush=True
            )
            return []

        if not isinstance(data, dict):
            return []

        attempts = data.get("attempts", [])

        return attempts if isinstance(attempts, list) else []


def record_attempt(userid, granted):
    attempt = {
        "timestamp": datetime.now().astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        ),
        "userid": userid if userid else "Unknown",
        "result": "Granted" if granted else "Denied"
    }

    with history_lock:
        try:
            if HISTORY_PATH.exists():
                content = HISTORY_PATH.read_text(
                    encoding="utf-8"
                ).strip()

                data = json.loads(content) if content else {
                    "attempts": []
                }
            else:
                data = {"attempts": []}

            attempts = data.get("attempts", [])

            if not isinstance(attempts, list):
                attempts = []

            attempts.insert(0, attempt)
            attempts = attempts[:500]

            temporary_path = HISTORY_PATH.with_suffix(".tmp")

            temporary_path.write_text(
                json.dumps({"attempts": attempts}, indent=2),
                encoding="utf-8"
            )

            temporary_path.replace(HISTORY_PATH)

        except Exception as error:
            print(
                f"[HISTORY] Could not save attempt: {error}",
                flush=True
            )


# ============================================================
# Application Status
# ============================================================

def set_latest_entry(message):
    global latest_entry

    with display_lock:
        latest_entry = message


def get_latest_entry():
    with display_lock:
        return latest_entry


def set_ble_status(message):
    global ble_status

    with display_lock:
        ble_status = message


def get_ble_status():
    with display_lock:
        return ble_status


# ============================================================
# BLE Writes
# ============================================================

async def send_access_result(client, granted, write_lock):
    response = b"1" if granted else b"0"

    async with write_lock:
        if not client.is_connected:
            raise BleakError("BLE client disconnected.")

        await client.write_gatt_char(
            CHARACTERISTIC_UUID,
            response,
            response=True
        )


async def heartbeat_loop(client, write_lock):
    print("[BLE] Heartbeat started.", flush=True)

    while client.is_connected:
        async with write_lock:
            if not client.is_connected:
                break

            await client.write_gatt_char(
                CHARACTERISTIC_UUID,
                b"H",
                response=True
            )

        print("[BLE] Heartbeat sent.", flush=True)

        await asyncio.sleep(HEARTBEAT_INTERVAL)


# ============================================================
# BLE Notification Handler
# ============================================================

async def process_notification(client, data, write_lock):
    userid = None
    granted = False

    try:
        message = data.decode("ascii").strip()

        # Expected format: USERID:PASSWORD
        userid, password = message.split(":", 1)

        if (
            not userid.isdigit()
            or not 1 <= len(userid) <= 6
            or not password.isdigit()
            or not 4 <= len(password) <= 6
        ):
            raise ValueError(
                "Invalid user ID or password format."
            )

        print(
            f"Received keypad input for user ID: {userid}",
            flush=True
        )

        users = load_users()

        granted = any(
            str(user.get("userid", "")) == userid
            and str(user.get("password", "")) == password
            for user in users
            if isinstance(user, dict)
        )

        decision = "granted" if granted else "denied"

        print(
            f"Access decision: {decision}",
            flush=True
        )

        set_latest_entry(
            f"User ID {userid}: access {decision}"
        )

    except Exception as error:
        print(
            f"Invalid keypad input received: {error}",
            flush=True
        )

        granted = False

        set_latest_entry("Invalid entry: access denied.")

    # Record attempts without recording passwords.
    record_attempt(userid, granted)

    if not client.is_connected:
        print(
            "Cannot send access result: BLE disconnected.",
            flush=True
        )
        return

    try:
        await send_access_result(
            client,
            granted,
            write_lock
        )

        print(
            f"Access result sent to ESP32: "
            f"{'1' if granted else '0'}",
            flush=True
        )

    except Exception as error:
        print(
            f"Failed to send access result: {error}",
            flush=True
        )


# ============================================================
# Find ESP32
# ============================================================

async def find_esp32():
    print(
        f"[BLE] Searching for {DEVICE_NAME}...",
        flush=True
    )

    def device_filter(device, advertisement):
        name = advertisement.local_name or device.name
        service_uuids = advertisement.service_uuids or []

        return (
            name == DEVICE_NAME
            or SERVICE_UUID.lower() in [
                uuid.lower() for uuid in service_uuids
            ]
        )

    device = await BleakScanner.find_device_by_filter(
        device_filter,
        timeout=20.0
    )

    if device is None:
        raise BleakError(
            f"{DEVICE_NAME} not found. "
            "Check that the ESP32 is powered on and advertising."
        )

    print(
        f"[BLE] Found {DEVICE_NAME} at {device.address}",
        flush=True
    )

    return device


# ============================================================
# BLE Worker
# ============================================================

async def ble_worker():
    print("[BLE] Worker started.", flush=True)

    while True:
        heartbeat_task = None

        try:
            set_ble_status(f"Searching for {DEVICE_NAME}...")

            device = await find_esp32()

            print(
                "[BLE] Attempting connection...",
                flush=True
            )

            async with BleakClient(
                device,
                timeout=20.0
            ) as client:

                print(
                    "[BLE] Connected to PascalESP32.",
                    flush=True
                )

                services = client.services

                service_found = any(
                    service.uuid.lower() == SERVICE_UUID.lower()
                    for service in services
                )

                if not service_found:
                    raise BleakError(
                        f"Service {SERVICE_UUID} not found."
                    )

                characteristic_found = any(
                    characteristic.uuid.lower()
                    == CHARACTERISTIC_UUID.lower()
                    for service in services
                    for characteristic in service.characteristics
                )

                if not characteristic_found:
                    raise BleakError(
                        f"Characteristic {CHARACTERISTIC_UUID} not found."
                    )

                print(
                    "[BLE] Service and characteristic verified.",
                    flush=True
                )

                # Serialize all writes to the shared characteristic.
                write_lock = asyncio.Lock()

                # Subscribe to keypad notifications.
                def notification_callback(sender, data):
                    asyncio.create_task(
                        process_notification(
                            client,
                            bytes(data),
                            write_lock
                        )
                    )

                await client.start_notify(
                    CHARACTERISTIC_UUID,
                    notification_callback
                )

                print(
                    "[BLE] Subscribed to keypad notifications.",
                    flush=True
                )

                set_ble_status(
                    "Connected; waiting for heartbeat."
                )

                # Start sending heartbeats immediately.
                heartbeat_task = asyncio.create_task(
                    heartbeat_loop(client, write_lock)
                )

                print(
                    "[BLE] Authentication service active.",
                    flush=True
                )

                try:
                    while client.is_connected:
                        if heartbeat_task.done():
                            # Propagate heartbeat errors.
                            await heartbeat_task

                        await asyncio.sleep(0.5)

                finally:
                    if heartbeat_task is not None:
                        heartbeat_task.cancel()

                        try:
                            await heartbeat_task
                        except asyncio.CancelledError:
                            pass

                print(
                    "[BLE] ESP32 disconnected.",
                    flush=True
                )

        except asyncio.CancelledError:
            raise

        except Exception as error:
            print(
                f"[BLE] Connection error: "
                f"{type(error).__name__}: {error}",
                flush=True
            )

        set_ble_status("BLE disconnected; reconnecting...")

        print(
            "[BLE] Retrying in 3 seconds...",
            flush=True
        )

        await asyncio.sleep(3)


# ============================================================
# BLE Event Loop
# ============================================================

def run_ble_loop():
    global ble_loop

    ble_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(ble_loop)

    print(
        "[BLE] Event loop initialized.",
        flush=True
    )

    try:
        ble_loop.run_until_complete(ble_worker())

    except Exception as error:
        print(
            f"[BLE] Event loop error: {error}",
            flush=True
        )

    finally:
        ble_loop.close()


# ============================================================
# Flask Routes
# ============================================================

@app.route("/", methods=["GET"])
def index():
    return render_template_string(
        PAGE,
        users=load_users(),
        status=get_ble_status(),
        latest=get_latest_entry(),
        message=request.args.get("message", "")
    )


@app.route("/inputs", methods=["GET"])
def inputs():
    return jsonify({
        "latest": get_latest_entry(),
        "ble_status": get_ble_status()
    })


@app.route("/history", methods=["GET"])
def history():
    return jsonify(load_history())


# ============================================================
# Add User
# ============================================================

@app.route("/add_user", methods=["POST"])
def add_user():
    userid = request.form.get("userid", "").strip()
    password = request.form.get("password", "").strip()

    if (
        not userid.isdigit()
        or not 1 <= len(userid) <= 6
        or not password.isdigit()
        or not 4 <= len(password) <= 6
    ):
        return redirect(
            url_for(
                "index",
                message=(
                    "Use a 1-6 digit ID and "
                    "a 4-6 digit password."
                )
            )
        )

    users = load_users()

    if any(
        str(user.get("userid", "")) == userid
        for user in users
        if isinstance(user, dict)
    ):
        return redirect(
            url_for(
                "index",
                message="That user ID already exists."
            )
        )

    users.append({
        "userid": userid,
        "password": password
    })

    save_users(users)

    print(
        f"[DATABASE] Added user {userid}.",
        flush=True
    )

    return redirect(
        url_for("index", message="User added successfully.")
    )


# ============================================================
# Remove User
# ============================================================

@app.route("/remove_user", methods=["POST"])
def remove_user():
    userid = request.form.get("userid", "").strip()

    if not userid.isdigit():
        return redirect(
            url_for(
                "index",
                message="Please enter a valid user ID."
            )
        )

    users = load_users()

    updated_users = [
        user
        for user in users
        if not isinstance(user, dict)
        or str(user.get("userid", "")) != userid
    ]

    if len(updated_users) == len(users):
        return redirect(
            url_for(
                "index",
                message="User ID not found."
            )
        )

    save_users(updated_users)

    print(
        f"[DATABASE] Removed user {userid}.",
        flush=True
    )

    return redirect(
        url_for("index", message="User removed successfully.")
    )


# ============================================================
# Modify User
# ============================================================

@app.route("/modify_user", methods=["POST"])
def modify_user():
    original_userid = request.form.get(
        "original_userid", ""
    ).strip()

    field = request.form.get("field", "").strip()
    new_value = request.form.get("new_value", "").strip()

    if not original_userid.isdigit():
        return redirect(
            url_for("index", message="Invalid original user ID.")
        )

    if field not in ("userid", "password"):
        return redirect(
            url_for("index", message="Invalid modification field.")
        )

    users = load_users()

    target_user = next(
        (
            user for user in users
            if isinstance(user, dict)
            and str(user.get("userid", "")) == original_userid
        ),
        None
    )

    if target_user is None:
        return redirect(
            url_for("index", message="User not found.")
        )

    # Validate the new value.
    if field == "userid":
        if not new_value.isdigit() or not 1 <= len(new_value) <= 6:
            return redirect(
                url_for(
                    "index",
                    message="User ID must contain 1-6 digits."
                )
            )

        # Prevent duplicate IDs.
        if any(
            isinstance(user, dict)
            and str(user.get("userid", "")) == new_value
            and user is not target_user
            for user in users
        ):
            return redirect(
                url_for(
                    "index",
                    message="That user ID already exists."
                )
            )

    elif field == "password":
        if not new_value.isdigit() or not 4 <= len(new_value) <= 6:
            return redirect(
                url_for(
                    "index",
                    message="Password must contain 4-6 digits."
                )
            )

    # Apply the modification.
    target_user[field] = new_value

    save_users(users)

    print(
        f"[DATABASE] Modified {field} for user "
        f"{original_userid}.",
        flush=True
    )

    return redirect(
        url_for("index", message=f"User {field} updated successfully.")
    )

# ============================================================
# HTML Interface
# ============================================================

PAGE = """
<!doctype html>
<html lang="en">

<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">

    <title>Safe Access</title>

    <style>
        body {
            font-family: Arial, sans-serif;
            max-width: 700px;
            margin: 40px auto;
            padding: 0 20px;
            background: #f5f5f5;
            color: #222;
        }

        h1 {
            margin-bottom: 25px;
        }
        
        table {
            width: 100%;
            border-collapse: collapse;
        }

        th, td {
            padding: 12px;
            text-align: left;
            border-bottom: 1px solid #eee;
        }

        th {
            background: #f5f5f5;
        }


        .section {
            background: white;
            padding: 20px;
            margin-bottom: 20px;
            border-radius: 8px;
            box-shadow: 0 2px 5px rgba(0,0,0,0.08);
        }

        label {
            display: block;
            margin-bottom: 8px;
        }

        input {
            display: block;
            width: 100%;
            box-sizing: border-box;
            padding: 10px;
            margin: 8px 0 15px;
            border: 1px solid #ccc;
            border-radius: 5px;
        }

        button {
            padding: 10px 16px;
            border: none;
            border-radius: 5px;
            cursor: pointer;
            background: #2563eb;
            color: white;
        }

        button:hover {
            opacity: 0.85;
        }

        .remove-button {
            background: #dc2626;
        }

        .status {
            font-weight: bold;
        }

        .message {
            padding: 10px;
            background: #e0e7ff;
            border-radius: 5px;
        }

        .user-row {
            display: flex;
            align-items: center;
            gap: 10px;
            flex-wrap: wrap;
            padding: 10px 0;
            border-bottom: 1px solid #eee;
        }

        .user-row span {
            min-width: 100px;
        }

        .password-field {
            width: 130px;
            margin: 0;
        }

        .reveal-button {
            padding: 8px 12px;
        }

        details {
            margin-top: 10px;
        }

        summary {
            cursor: pointer;
            font-weight: bold;
            padding: 10px 0;
        }

        .history-item {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 10px;
            padding: 10px 0;
            border-bottom: 1px solid #eee;
            flex-wrap: wrap;
        }

        .granted {
            color: green;
            font-weight: bold;
        }

        .denied {
            color: red;
            font-weight: bold;
        }

        .history-time {
            color: #666;
            font-size: 13px;
        }

        #history-list {
            list-style: none;
            padding: 0;
        }

        .history-controls {
            margin: 10px 0;
        }

        .modify-details {
            position: relative;
            margin: 0;
        }

    .modify-button {
        display: inline-block;
        background: #2563eb;
        color: white;
        padding: 8px 12px;
        border-radius: 5px;
        cursor: pointer;
        font-weight: normal;
    }

    .modify-button:hover {
        opacity: 0.85;
    }

    .modify-form {
        min-width: 220px;
        padding: 12px;
        margin-top: 10px;
        background: #f5f5f5;
        border: 1px solid #ddd;
        border-radius: 5px;
    }

    .modify-form label {
        margin-top: 10px;
    }

    .modify-form input,
    .modify-form select {
        width: 100%;
        box-sizing: border-box;
        padding: 9px;
        margin: 8px 0;
        border: 1px solid #ccc;
        border-radius: 5px;
    }

    .modify-form button {
        margin-top: 8px;
    }
    </style>
</head>

<body>

    <h1>Safe Access</h1>

    <div class="section">

        <h2>System Status</h2>

        <p>
            BLE status:
            <span class="status" id="ble-status">
                {{ status }}
            </span>
        </p>

        <p>
            Latest keypad result:
            <span id="latest">{{ latest }}</span>
        </p>

    </div>

    <div class="section">

        <h2>Add User</h2>

        <form method="post" action="{{ url_for('add_user') }}">

            <label for="add-userid">User ID</label>

            <input
                id="add-userid"
                name="userid"
                type="text"
                inputmode="numeric"
                pattern="[0-9]{1,6}"
                maxlength="6"
                required
            >

            <label for="add-password">Password</label>

            <input
                id="add-password"
                name="password"
                type="password"
                inputmode="numeric"
                pattern="[0-9]{4,6}"
                minlength="4"
                maxlength="6"
                required
            >

            <button type="submit">Add User</button>

        </form>

    </div>

    <div class="section">

        <h2>Remove User</h2>

        <form method="post" action="{{ url_for('remove_user') }}">

            <label for="remove-userid">User ID</label>

            <input
                id="remove-userid"
                name="userid"
                type="text"
                inputmode="numeric"
                pattern="[0-9]{1,6}"
                maxlength="6"
                required
            >

            <button class="remove-button" type="submit">
                Remove User
            </button>

        </form>

    </div>

   
<div class="section">

    <h2>Registered Users</h2>

    {% if users %}

        <table>
            <thead>
                <tr>
                    <th>User ID</th>
                    <th>Password</th>
                    <th>Actions</th>
                </tr>
            </thead>

            <tbody>
                {% for user in users %}
                    <tr>
                        <td>{{ user["userid"] }}</td>

                        <td>{{ user.get("password", "") }}</td>

                        <td>
                            <details class="modify-details">

                                <summary class="modify-button">
                                    Modify
                                </summary>

                                <form
                                    method="post"
                                    action="{{ url_for('modify_user') }}"
                                    class="modify-form"
                                >

                                    <input
                                        type="hidden"
                                        name="original_userid"
                                        value="{{ user['userid'] }}"
                                    >

                                    <label>
                                        What would you like to modify?
                                    </label>

                                    <select
                                        name="field"
                                        class="modify-select"
                                        required
                                    >
                                        <option value="userid">
                                            User ID
                                        </option>

                                        <option value="password">
                                            Password
                                        </option>
                                    </select>

                                    <label>
                                        New value
                                    </label>

                                    <input
                                        type="password"
                                        name="new_value"
                                        inputmode="numeric"
                                        pattern="[0-9]{1,6}"
                                        maxlength="6"
                                        placeholder="Enter new value"
                                        required
                                    >

                                    <button type="submit">
                                        Save Changes
                                    </button>

                                </form>

                            </details>
                        </td>
                    </tr>
                {% endfor %}
            </tbody>
        </table>

    {% else %}

        <p>No registered users.</p>

    {% endif %}

</div>


    <div class="section">

        <h2>Attempt History</h2>

        <details id="history-dropdown">

            <summary>View previous attempts</summary>

            <div class="history-controls">

                <button
                    type="button"
                    onclick="refreshHistory()"
                >
                    Refresh History
                </button>

            </div>

            <ul id="history-list">
                <li>Loading history...</li>
            </ul>

        </details>

    </div>

    {% if message %}
        <p class="message">{{ message }}</p>
    {% endif %}

    <script>

        function togglePassword(button) {
            const input = button.previousElementSibling;

            if (input.type === "password") {
                input.type = "text";
                button.textContent = "Hide";
            } else {
                input.type = "password";
                button.textContent = "Show";
            }
        }


        async function refreshStatus() {
            try {
                const response = await fetch("/inputs");
                const data = await response.json();

                document.getElementById("latest").textContent =
                    data.latest;

                document.getElementById("ble-status").textContent =
                    data.ble_status;

            } catch (error) {
                console.error(
                    "Could not refresh status:",
                    error
                );
            }
        }


        async function refreshHistory() {
            const historyList =
                document.getElementById("history-list");

            try {
                const response = await fetch("/history");

                if (!response.ok) {
                    throw new Error("History request failed.");
                }

                const attempts = await response.json();

                historyList.innerHTML = "";

                if (attempts.length === 0) {
                    historyList.textContent =
                        "No previous attempts.";

                    return;
                }

                attempts.forEach(attempt => {

                    const item = document.createElement("li");
                    item.className = "history-item";

                    const information =
                        document.createElement("div");

                    const user = document.createElement("div");

                    user.textContent =
                        "User ID: " + attempt.userid;

                    const time = document.createElement("div");

                    time.className = "history-time";

                    time.textContent = attempt.timestamp;

                    information.appendChild(user);
                    information.appendChild(time);

                    const result =
                        document.createElement("span");

                    result.textContent = attempt.result;

                    result.className =
                        attempt.result === "Granted"
                            ? "granted"
                            : "denied";

                    item.appendChild(information);
                    item.appendChild(result);

                    historyList.appendChild(item);

                });

            } catch (error) {

                historyList.textContent =
                    "Could not load history.";

                console.error(
                    "History error:",
                    error
                );
            }
        }


        document
            .getElementById("history-dropdown")
            .addEventListener("toggle", function() {

                if (this.open) {
                    refreshHistory();
                }

            });


        refreshStatus();

        setInterval(refreshStatus, 1000);

    </script>

</body>
</html>
"""


# ============================================================
# Application Startup
# ============================================================

if __name__ == "__main__":

    print(
        "[MAIN] Starting Safe Access application...",
        flush=True
    )

    try:
        load_users()
        load_history()

    except Exception as error:
        print(
            f"[DATABASE] Startup error: {error}",
            flush=True
        )
        raise

    ble_thread = threading.Thread(
        target=run_ble_loop,
        daemon=True,
        name="BLE-Thread"
    )

    ble_thread.start()

    print(
        "[MAIN] BLE background thread started.",
        flush=True
    )

    print(
        "[MAIN] Starting Flask server...",
        flush=True
    )

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        threaded=True,
        use_reloader=False
    )
