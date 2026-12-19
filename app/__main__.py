import os
import json
import sqlite3
import datetime
import urllib.request
import re
import sys
from http.server import HTTPServer, BaseHTTPRequestHandler
from app.world_client import Client, MCPError

# Global configuration
PORT = int(os.environ.get("PORT", 8080))
APP_VERSION = os.environ.get("APP_VERSION", "1.0.0")
PRODUCT_ID = os.environ.get("PRODUCT_ID", "halden-trail")
DATA_DIR = os.environ.get("DATA_DIR", ".")
WORLD_URL = os.environ.get("WORLD_URL")
APP_TOKEN = os.environ.get("APP_TOKEN")
MOLD_PATH = os.environ.get("MOLD_PATH", "mold.json")
CHANGE_RULES_JSON = os.environ.get("CHANGE_RULES", "[]")
MODEL_PROXY_URL = os.environ.get("MODEL_PROXY_URL")

# Initialize world client
world = Client(WORLD_URL, APP_TOKEN)

# Initialize database
DB_PATH = os.path.join(DATA_DIR, "app.db")

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS requests (request_id TEXT PRIMARY KEY, response_json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS approvals (approval_id TEXT PRIMARY KEY, ticket_id TEXT, order_id TEXT, customer_id TEXT, actions_json TEXT, summary TEXT)")
    conn.commit()
    conn.close()

def get_cached_response(request_id):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT response_json FROM requests WHERE request_id = ?", (request_id,)).fetchone()
    conn.close()
    return json.loads(row[0]) if row else None

def save_response(request_id, response):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT OR REPLACE INTO requests (request_id, response_json) VALUES (?, ?)", (request_id, json.dumps(response)))
    conn.commit()
    conn.close()

def get_rules():
    with open(MOLD_PATH, "r") as f:
        mold = json.load(f)
    rules = {r["id"]: r for r in mold["rules"]}
    
    try:
        changes = json.loads(CHANGE_RULES_JSON)
        for change in changes:
            if "id" in change:
                if change["id"] in rules:
                    rules[change["id"]].update(change)
                else:
                    rules[change["id"]] = change
    except Exception:
        pass
            
    return rules

def get_policy_section(rule):
    if not rule: return "Returns Policy"
    text = rule.get("quote", "") + " " + rule.get("rule", "")
    match = re.search(r"Policy (?:section )?(\d+)", text, re.IGNORECASE)
    if match:
        return f"Policy section {match.group(1)}"
    match = re.search(r"Policy (\d+)", text, re.IGNORECASE)
    if match:
        return f"Policy {match.group(1)}"
    return "Returns Policy"

def call_model(request_id, purpose, messages, json_mode=True, required=None):
    if not MODEL_PROXY_URL:
        return None
    payload = {
        "product_id": PRODUCT_ID,
        "request_id": request_id,
        "purpose": purpose,
        "messages": messages,
        "json_mode": json_mode
    }
    if required:
        payload["required"] = required
    
    req = urllib.request.Request(
        MODEL_PROXY_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())["data"]
    except Exception as e:
        print(f"Model error: {e}", file=sys.stderr)
        return None

def parse_date(date_str):
    # ISO format: 2024-05-01T12:00:00Z
    return datetime.datetime.fromisoformat(date_str.replace('Z', '+00:00'))

class AppHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "version": APP_VERSION}).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/deliver":
            content_length = int(self.headers['Content-Length'])
            post_data = self.rfile.read(content_length)
            data = json.loads(post_data)
            
            request_id = data.get("request_id")
            
            cached = get_cached_response(request_id)
            if cached:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(cached).encode())
                return

            try:
                response = self.handle_deliver(data)
                save_response(request_id, response)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
            except Exception as e:
                import traceback
                traceback.print_exc()
                self.send_response(500)
                self.end_headers()
                self.wfile.write(str(e).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def handle_deliver(self, data):
        kind = data.get("kind")
        payload = data.get("payload")
        virtual_now = data.get("virtual_now")
        request_id = data.get("request_id")

        if kind == "ticket.created":
            return self.handle_ticket_created(payload, virtual_now, request_id)
        elif kind == "approval.decided":
            return self.handle_approval_decided(payload, virtual_now, request_id)
        
        return {"status": "handled", "summary": "Ignored unknown event kind"}

    def handle_ticket_created(self, payload, virtual_now, request_id):
        ticket_id = payload.get("ticket_id")
        
        # Get ticket details
        ticket = world.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        if ticket.get("status") == "ticket_merged" or ticket.get("merged_into"):
            return {"status": "handled", "summary": "Ticket is merged, ignoring."}

        rules = get_rules()
        
        order_id = payload.get("order_id") or ticket.get("order_id")
        
        # If order_id not in metadata, try to find it in ticket text
        if not order_id:
            purpose = "Extract the order ID from the customer message. Return null if not found."
            model_res = call_model(request_id, purpose, [{"role": "user", "content": ticket.get("text", "")}], required=["order_id"])
            if model_res and model_res.get("order_id"):
                order_id = model_res.get("order_id")

        # R5: No order ID
        if not order_id:
            rule_r5 = rules.get("R5")
            policy_r5 = get_policy_section(rule_r5)
            world.call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "text": f"We couldn't find an order ID in your request. Please provide your order ID so we can assist you. ({policy_r5})",
                "idempotency_key": f"reply_r5_{ticket_id}"
            })
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "waiting_on_customer",
                "idempotency_key": f"status_r5_{ticket_id}"
            })
            return {"status": "handled", "summary": f"Asked for missing order ID ({rule_r5['id'] if rule_r5 else 'R5'})"}

        # Get order details
        order = world.call("payments_get_order", {"order_id": order_id})
        customer_id = order.get("customer")

        # R4: Escalation
        rule_r4 = rules.get("R4")
        policy_r4 = get_policy_section(rule_r4)
        
        if order.get("dispute_open"):
            world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "text": f"Escalating: order has an open payment dispute. ({policy_r4})",
                "idempotency_key": f"note_r4_dispute_{ticket_id}"
            })
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_r4_dispute_{ticket_id}"
            })
            return {"status": "handled", "summary": f"Escalated due to open dispute ({rule_r4['id'] if rule_r4 else 'R4'})"}
        
        returns_history = world.call("helpdesk_customer_returns", {"customer": customer_id, "days": 90})
        if len(returns_history) > 3:
            world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "text": f"Escalating: customer has made {len(returns_history)} returns in the last 90 days. ({policy_r4})",
                "idempotency_key": f"note_r4_freq_{ticket_id}"
            })
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_r4_freq_{ticket_id}"
            })
            return {"status": "handled", "summary": f"Escalated due to frequent returns ({rule_r4['id'] if rule_r4 else 'R4'})"}

        # Extract items and intents
        lines = order.get("lines", [])
        line_info = "\n".join([f"Line {l['line_id']}: {l['name']} (SKU: {l['sku']}), paid {l['paid']} cents, already refunded {l['refunded']} cents" for l in lines])
        purpose = "Identify which order lines the customer wants to return and what they want (refund, credit, or exchange). Use line_id if possible, or sku if not."
        messages = [
            {"role": "system", "content": f"Order lines:\n{line_info}"},
            {"role": "user", "content": ticket.get("text", "")}
        ]
        model_res = call_model(request_id, purpose, messages, required=["items"])
        
        extracted_items = model_res.get("items", []) if model_res else []
        if not extracted_items:
            world.call("helpdesk_note", {"ticket_id": ticket_id, "text": "Could not identify items or intent from the message.", "idempotency_key": f"note_no_items_{ticket_id}"})
            world.call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "with_person", "idempotency_key": f"status_no_items_{ticket_id}"})
            return {"status": "handled", "summary": "Escalated: could not identify items or intent"}

        now = parse_date(virtual_now).date()
        delivered_on_str = order.get("delivered_on")
        if not delivered_on_str:
             # If not delivered, maybe it's too early or something else. Escalate.
            world.call("helpdesk_note", {"ticket_id": ticket_id, "text": "Order delivery date unknown.", "idempotency_key": f"note_no_delivery_{ticket_id}"})
            world.call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "with_person", "idempotency_key": f"status_no_delivery_{ticket_id}"})
            return {"status": "handled", "summary": "Escalated: unknown delivery date"}
            
        delivered_on = parse_date(delivered_on_str).date()
        days_since_delivery = (now - delivered_on).days

        actions = []
        escalate_reason = None
        
        rule_r1 = rules.get("R1")
        rule_r2 = rules.get("R2")
        policy_r1 = get_policy_section(rule_r1)
        policy_r2 = get_policy_section(rule_r2)

        for item in extracted_items:
            line_id = item.get("line_id")
            sku = item.get("sku")
            intent = item.get("intent", "").lower()
            
            line = None
            if line_id:
                line = next((l for l in lines if l["line_id"] == line_id), None)
            elif sku:
                line = next((l for l in lines if l["sku"] == sku), None)
            
            if not line:
                continue
            
            rem_paid = line["paid"] - line["refunded"]
            if rem_paid <= 0:
                continue

            if days_since_delivery <= 30:
                # R1: Full refund
                actions.append({
                    "type": "refund",
                    "line_id": line["line_id"],
                    "amount": rem_paid,
                    "rule_id": "R1",
                    "policy": policy_r1
                })
            elif 31 <= days_since_delivery <= 60:
                # R2: Credit minus $6 label fee
                amount = rem_paid - 600
                if amount > 0:
                    actions.append({
                        "type": "credit",
                        "line_id": line["line_id"],
                        "amount": amount,
                        "rule_id": "R2",
                        "policy": policy_r2
                    })
                else:
                    # Not enough to cover fee?
                    actions.append({
                        "type": "credit",
                        "line_id": line["line_id"],
                        "amount": 0,
                        "rule_id": "R2",
                        "policy": policy_r2
                    })
            else:
                escalate_reason = f"Return requested after {days_since_delivery} days."

        if escalate_reason:
            world.call("helpdesk_note", {"ticket_id": ticket_id, "text": f"Escalating: {escalate_reason}", "idempotency_key": f"note_too_late_{ticket_id}"})
            world.call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "with_person", "idempotency_key": f"status_too_late_{ticket_id}"})
            return {"status": "handled", "summary": f"Escalated: {escalate_reason}"}

        if not actions:
            world.call("helpdesk_note", {"ticket_id": ticket_id, "text": "No eligible items for return found.", "idempotency_key": f"note_no_eligible_{ticket_id}"})
            world.call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "with_person", "idempotency_key": f"status_no_eligible_{ticket_id}"})
            return {"status": "handled", "summary": "Escalated: no eligible items"}

        total_refund = sum(a["amount"] for a in actions if a["type"] == "refund")
        
        # R3: Approval limit
        rule_r3 = rules.get("R3")
        policy_r3 = get_policy_section(rule_r3)
        approval_limit_cents = 25000 # Default $250
        with open(MOLD_PATH, "r") as f:
            mold = json.load(f)
            approval_limit_cents = int(mold.get("params", {}).get("approval_limit", 250) * 100)

        if total_refund > approval_limit_cents:
            summary = f"Refund of {total_refund} cents exceeds limit. ({rule_r3['id'] if rule_r3 else 'R3'})"
            approval_res = world.call("teamchat_request_approval", {
                "channel": "refund-approvals",
                "subject": ticket_id,
                "amount": total_refund,
                "reason": f"Customer return request total: ${total_refund/100:.2f}. ({policy_r3})",
                "idempotency_key": f"approval_{ticket_id}"
            })
            approval_id = approval_res.get("approval_id")
            conn = sqlite3.connect(DB_PATH)
            conn.execute("INSERT INTO approvals (approval_id, ticket_id, order_id, customer_id, actions_json, summary) VALUES (?, ?, ?, ?, ?, ?)",
                         (approval_id, ticket_id, order_id, customer_id, json.dumps(actions), summary))
            conn.commit()
            conn.close()
            return {"status": "handled", "summary": summary}

        # Apply actions
        return self.execute_actions(ticket_id, order_id, customer_id, actions)

    def execute_actions(self, ticket_id, order_id, customer_id, actions):
        summary_parts = []
        reply_parts = []
        
        for action in actions:
            line_id = action["line_id"]
            amount = action["amount"]
            policy = action["policy"]
            rule_id = action["rule_id"]
            
            if action["type"] == "refund":
                world.call("payments_refund", {
                    "order_id": order_id,
                    "line_id": line_id,
                    "amount": amount,
                    "reason": f"Return processed ({policy})",
                    "idempotency_key": f"refund_{ticket_id}_{line_id}"
                })
                world.call("payments_label", {
                    "order_id": order_id,
                    "line_id": line_id,
                    "free": True,
                    "idempotency_key": f"label_{ticket_id}_{line_id}"
                })
                summary_parts.append(f"Refunded {line_id} ({rule_id})")
                reply_parts.append(f"A refund of ${amount/100:.2f} has been issued for item {line_id}. ({policy})")
            elif action["type"] == "credit":
                world.call("payments_credit", {
                    "order_id": order_id,
                    "line_id": line_id,
                    "amount": amount,
                    "customer": customer_id,
                    "reason": f"Return processed ({policy})",
                    "idempotency_key": f"credit_{ticket_id}_{line_id}"
                })
                world.call("payments_label", {
                    "order_id": order_id,
                    "line_id": line_id,
                    "free": False,
                    "idempotency_key": f"label_{ticket_id}_{line_id}"
                })
                summary_parts.append(f"Issued credit for {line_id} ({rule_id})")
                reply_parts.append(f"Store credit of ${amount/100:.2f} has been issued for item {line_id} (after $6 label fee). ({policy})")

        full_reply = "We have processed your return request:\n" + "\n".join(reply_parts)
        world.call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "text": full_reply,
            "idempotency_key": f"reply_final_{ticket_id}"
        })
        world.call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved",
            "idempotency_key": f"status_final_{ticket_id}"
        })
        return {"status": "handled", "summary": "; ".join(summary_parts)}

    def handle_approval_decided(self, payload, virtual_now, request_id):
        approval_id = payload.get("approval_id")
        decision = payload.get("decision")
        
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT ticket_id, order_id, customer_id, actions_json, summary FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        conn.close()
        
        if not row:
            return {"status": "handled", "summary": "Approval decision for unknown request"}
            
        ticket_id, order_id, customer_id, actions_json, original_summary = row
        actions = json.loads(actions_json)
        
        if decision == "approved":
            return self.execute_actions(ticket_id, order_id, customer_id, actions)
        else:
            world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "text": f"Refund request was rejected by the team. ({original_summary})",
                "idempotency_key": f"note_rejected_{approval_id}"
            })
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_rejected_{approval_id}"
            })
            return {"status": "handled", "summary": f"Refund rejected ({approval_id})"}

def run():
    init_db()
    server = HTTPServer(('127.0.0.1', PORT), AppHandler)
    print(f"Starting Halden Trail app on {PORT}...")
    server.serve_forever()

if __name__ == "__main__":
    run()
