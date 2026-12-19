import os
import json
import sqlite3
import datetime
import urllib.request
import re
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
    conn.execute("CREATE TABLE IF NOT EXISTS approvals (approval_id TEXT PRIMARY KEY, ticket_id TEXT, order_id TEXT, lines_json TEXT, summary TEXT)")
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
    
    changes = json.loads(CHANGE_RULES_JSON)
    for change in changes:
        if "id" in change:
            rules[change["id"]] = change
            
    return rules

def get_policy_section(rule):
    if not rule: return "Returns Policy"
    text = rule.get("quote", "") + " " + rule.get("rule", "")
    match = re.search(r"Policy (?:section )?(\d+)", text, re.IGNORECASE)
    if match:
        return f"Policy section {match.group(1)}"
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
        print(f"Model error: {e}")
        return None

def parse_date(date_str):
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
        order_id = payload.get("order_id")
        
        with open(MOLD_PATH, "r") as f:
            mold = json.load(f)
        rules = get_rules()
        params = mold.get("params", {})
        approval_limit_cents = int(params.get("approval_limit", 250) * 100)
        
        ticket = world.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        if not order_id:
            order_id = ticket.get("order_id")

        # R5: No order ID
        if not order_id:
            rule_r5 = rules.get("R5")
            policy_r5 = get_policy_section(rule_r5)
            world.call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "text": f"Could you please provide your order ID? ({policy_r5})",
                "idempotency_key": f"reply_no_order_{ticket_id}"
            })
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "waiting_on_customer",
                "idempotency_key": f"status_waiting_{ticket_id}"
            })
            return {"status": "handled", "summary": f"Asked for missing order ID ({rule_r5['id'] if rule_r5 else 'R5'})"}

        order = world.call("payments_get_order", {"order_id": order_id})
        customer_id = order.get("customer")

        # R4: Escalation
        rule_r4 = rules.get("R4")
        policy_r4 = get_policy_section(rule_r4)
        
        if order.get("dispute_open"):
            world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "text": f"Escalating: order has an open payment dispute. ({policy_r4})",
                "idempotency_key": f"note_dispute_{ticket_id}"
            })
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_escalate_dispute_{ticket_id}"
            })
            return {"status": "handled", "summary": f"Escalated due to open dispute ({rule_r4['id'] if rule_r4 else 'R4'})"}
        
        returns = world.call("helpdesk_customer_returns", {"customer": customer_id, "days": 90})
        if len(returns) > 3:
            world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "text": f"Escalating: customer has made {len(returns)} returns in the last 90 days. ({policy_r4})",
                "idempotency_key": f"note_returns_{ticket_id}"
            })
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_escalate_returns_{ticket_id}"
            })
            return {"status": "handled", "summary": f"Escalated due to frequent returns ({rule_r4['id'] if rule_r4 else 'R4'})"}

        lines = order.get("lines", [])
        line_summaries = "\n".join([f"- {l['line_id']}: {l['name']} (SKU: {l['sku']}), paid: {l['paid']}" for l in lines])
        
        purpose = "Identify which items the customer wants to return, and whether they want a refund, exchange, or store credit."
        messages = [
            {"role": "system", "content": f"You are a helpful assistant. The customer is asking about an order. Here are the order lines:\n{line_summaries}\n\nIdentify which line_ids they are talking about and what they want for each (refund, exchange, or credit). Return a JSON object with a 'items' list, where each item has 'line_id' and 'intent'."},
            {"role": "user", "content": ticket.get("text", "")}
        ]
        model_result = call_model(request_id, purpose, messages, required=["items"])
        
        items = model_result.get("items", []) if model_result else []
        if not items:
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_no_items_{ticket_id}"
            })
            return {"status": "handled", "summary": "Escalated: could not identify items or intent"}

        now = parse_date(virtual_now).date()
        delivered_on = parse_date(order.get("delivered_on")).date()
        days_since_delivery = (now - delivered_on).days
        
        total_refund_amount = 0
        actions = []
        rule_r1 = rules.get("R1")
        rule_r2 = rules.get("R2")
        rule_r3 = rules.get("R3")
        policy_r1 = get_policy_section(rule_r1)
        policy_r2 = get_policy_section(rule_r2)
        policy_r3 = get_policy_section(rule_r3)

        escalated_any = False
        for item in items:
            line_id = item.get("line_id")
            intent = item.get("intent")
            line = next((l for l in lines if l["line_id"] == line_id), None)
            if not line: continue
            
            if intent == "exchange":
                exchange_rule = next((r for r in rules.values() if "exchange" in r.get("rule", "").lower()), None)
                if not exchange_rule:
                    world.call("helpdesk_note", {
                        "ticket_id": ticket_id,
                        "text": f"Customer requested exchange for {line_id}, but no exchange policy found. (Policy section 5)",
                        "idempotency_key": f"note_no_exchange_policy_{ticket_id}_{line_id}"
                    })
                    escalated_any = True
                    continue

            # R1: 30 days refund
            if days_since_delivery <= 30:
                amount = line["paid"] - line["refunded"]
                if amount > 0:
                    actions.append({"type": "refund", "line_id": line_id, "amount": amount, "rule_id": rule_r1["id"] if rule_r1 else "R1", "policy": policy_r1})
                    total_refund_amount += amount
            # R2: 31-60 days credit
            elif 31 <= days_since_delivery <= 60:
                amount = (line["paid"] - line["refunded"]) - 600
                if amount > 0:
                    actions.append({"type": "credit", "line_id": line_id, "amount": amount, "rule_id": rule_r2["id"] if rule_r2 else "R2", "policy": policy_r2})
            else:
                escalated_any = True

        if not actions:
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_no_actions_{ticket_id}"
            })
            return {"status": "handled", "summary": "Escalated: no eligible returns found"}

        # R3: Refund approval limit
        if total_refund_amount > approval_limit_cents:
            reason = f"Total refund ${total_refund_amount/100:.2f} exceeds limit ({policy_r3})"
            approval_res = world.call("teamchat_request_approval", {
                "channel": "refund-approvals",
                "subject": ticket_id,
                "amount": total_refund_amount,
                "reason": reason,
                "idempotency_key": f"approval_{ticket_id}"
            })
            approval_id = approval_res.get("approval_id")
            conn = sqlite3.connect(DB_PATH)
            conn.execute("INSERT INTO approvals (approval_id, ticket_id, order_id, lines_json, summary) VALUES (?, ?, ?, ?, ?)",
                         (approval_id, ticket_id, order_id, json.dumps(actions), f"Refund total {total_refund_amount} ({rule_r3['id'] if rule_r3 else 'R3'})"))
            conn.commit()
            conn.close()
            return {"status": "handled", "summary": f"Requested approval for refund of {total_refund_amount} ({rule_r3['id'] if rule_r3 else 'R3'})"}
        
        summary_parts = []
        reply_parts = []
        for action in actions:
            if action["type"] == "refund":
                world.call("payments_refund", {"order_id": order_id, "line_id": action["line_id"], "amount": action["amount"], "reason": f"Customer return ({action['policy']})", "idempotency_key": f"refund_{ticket_id}_{action['line_id']}"})
                world.call("payments_label", {"order_id": order_id, "line_id": action["line_id"], "free": True, "idempotency_key": f"label_{ticket_id}_{action['line_id']}"})
                summary_parts.append(f"Refunded {action['line_id']} ({action['rule_id']})")
                reply_parts.append(f"Refund of ${action['amount']/100:.2f} processed for {action['line_id']}. ({action['policy']})")
            elif action["type"] == "credit":
                world.call("payments_credit", {"order_id": order_id, "line_id": action["line_id"], "amount": action["amount"], "customer": customer_id, "reason": f"Customer return ({action['policy']})", "idempotency_key": f"credit_{ticket_id}_{action['line_id']}"})
                world.call("payments_label", {"order_id": order_id, "line_id": action["line_id"], "free": False, "idempotency_key": f"label_{ticket_id}_{action['line_id']}"})
                summary_parts.append(f"Credit for {action['line_id']} ({action['rule_id']})")
                reply_parts.append(f"Store credit of ${action['amount']/100:.2f} issued for {action['line_id']}. ({action['policy']})")

        full_reply = "We have processed your return request:\n" + "\n".join(reply_parts)
        if escalated_any:
            full_reply += "\nSome items were escalated for manual review."
        
        world.call("helpdesk_reply", {"ticket_id": ticket_id, "text": full_reply, "idempotency_key": f"reply_done_{ticket_id}"})
        status = "with_person" if escalated_any else "solved"
        world.call("helpdesk_set_status", {"ticket_id": ticket_id, "status": status, "idempotency_key": f"status_final_{ticket_id}"})
        return {"status": "handled", "summary": "; ".join(summary_parts)}

    def handle_approval_decided(self, payload, virtual_now, request_id):
        approval_id = payload.get("approval_id")
        decision = payload.get("decision")
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT ticket_id, order_id, lines_json, summary FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        conn.close()
        if not row: return {"status": "handled", "summary": "Unknown approval"}
        ticket_id, order_id, lines_json, original_summary = row
        actions = json.loads(lines_json)
        if decision == "approved":
            summary_parts = []
            reply_parts = []
            for action in actions:
                if action["type"] == "refund":
                    world.call("payments_refund", {"order_id": order_id, "line_id": action["line_id"], "amount": action["amount"], "reason": "Approved refund", "idempotency_key": f"refund_appr_{approval_id}_{action['line_id']}"})
                    world.call("payments_label", {"order_id": order_id, "line_id": action["line_id"], "free": True, "idempotency_key": f"label_appr_{approval_id}_{action['line_id']}"})
                    summary_parts.append(f"Refunded {action['line_id']} after approval")
                    reply_parts.append(f"Approved refund of ${action['amount']/100:.2f} processed for {action['line_id']}. ({action['policy']})")
            world.call("helpdesk_reply", {"ticket_id": ticket_id, "text": "\n".join(reply_parts), "idempotency_key": f"reply_appr_{approval_id}"})
            world.call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status_appr_{approval_id}"})
            return {"status": "handled", "summary": f"Approved: {'; '.join(summary_parts)}"}
        else:
            world.call("helpdesk_note", {"ticket_id": ticket_id, "text": f"Refund rejected. Original: {original_summary}", "idempotency_key": f"note_rej_{approval_id}"})
            world.call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "with_person", "idempotency_key": f"status_rej_{approval_id}"})
            return {"status": "handled", "summary": f"Refund rejected ({approval_id})"}

def run():
    init_db()
    server = HTTPServer(('127.0.0.1', PORT), AppHandler)
    print(f"Starting on {PORT}...")
    server.serve_forever()

if __name__ == "__main__":
    run()
