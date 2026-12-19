import http.server
import json
import os
import sqlite3
import datetime
import urllib.request
import re
import traceback
from app.world_client import Client, MCPError

# Global world client
world = None
db_conn = None
current_request_id = None

def init_db():
    data_dir = os.environ.get("DATA_DIR", ".")
    os.makedirs(data_dir, exist_ok=True)
    db_path = os.path.join(data_dir, "app.db")
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("CREATE TABLE IF NOT EXISTS processed_requests (request_id TEXT PRIMARY KEY, response_json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS pending_approvals (approval_id TEXT PRIMARY KEY, ticket_id TEXT, order_id TEXT, line_id TEXT, amount INTEGER, rule_id TEXT, policy_text TEXT)")
    conn.commit()
    return conn

def get_cached_response(request_id):
    cursor = db_conn.cursor()
    cursor.execute("SELECT response_json FROM processed_requests WHERE request_id = ?", (request_id,))
    row = cursor.fetchone()
    if row:
        return json.loads(row[0])
    return None

def cache_response(request_id, response):
    db_conn.execute("INSERT OR REPLACE INTO processed_requests (request_id, response_json) VALUES (?, ?)",
                   (request_id, json.dumps(response)))
    db_conn.commit()

def save_pending_approval(approval_id, ticket_id, order_id, line_id, amount, rule_id, policy_text):
    db_conn.execute("INSERT INTO pending_approvals (approval_id, ticket_id, order_id, line_id, amount, rule_id, policy_text) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (approval_id, ticket_id, order_id, line_id, amount, rule_id, policy_text))
    db_conn.commit()

def get_pending_approval(approval_id):
    cursor = db_conn.cursor()
    cursor.execute("SELECT ticket_id, order_id, line_id, amount, rule_id, policy_text FROM pending_approvals WHERE approval_id = ?", (approval_id,))
    row = cursor.fetchone()
    if row:
        return {
            "ticket_id": row[0],
            "order_id": row[1],
            "line_id": row[2],
            "amount": row[3],
            "rule_id": row[4],
            "policy_text": row[5]
        }
    return None

def delete_pending_approval(approval_id):
    db_conn.execute("DELETE FROM pending_approvals WHERE approval_id = ?", (approval_id,))
    db_conn.commit()

def has_pending_approvals(ticket_id):
    cursor = db_conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM pending_approvals WHERE ticket_id = ?", (ticket_id,))
    return cursor.fetchone()[0] > 0

def call_model(purpose, messages, json_mode=False, required=None):
    url = os.environ.get("MODEL_PROXY_URL")
    if not url:
        return None
    payload = {
        "product_id": os.environ.get("PRODUCT_ID"),
        "request_id": current_request_id,
        "purpose": purpose,
        "messages": messages,
    }
    if json_mode:
        payload["json_mode"] = True
    if required:
        payload["required"] = required
    
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.loads(r.read().decode())
            return res.get("data")
    except Exception as e:
        print(f"Model proxy error: {e}")
        return None

def date_diff(virtual_now, delivered_on):
    try:
        # virtual_now might be "2024-10-25T14:30:00Z", we only need the date part
        d1 = datetime.date.fromisoformat(virtual_now.split('T')[0])
        d2 = datetime.date.fromisoformat(delivered_on.split('T')[0])
        return (d1 - d2).days
    except Exception as e:
        print(f"Error calculating date diff: {e}")
        return 999

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/health':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "version": os.environ.get("APP_VERSION", "1.0.0")}).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == '/deliver':
            content_length = int(self.headers['Content-Length'])
            post_data = self.rfile.read(content_length)
            data = json.loads(post_data.decode('utf-8'))
            
            request_id = data.get("request_id")
            global current_request_id
            current_request_id = request_id
            
            cached_response = get_cached_response(request_id)
            if cached_response:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(cached_response).encode())
                return

            try:
                response = self.process_delivery(data)
                cache_response(request_id, response)
                
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())
            except Exception as e:
                traceback.print_exc()
                self.send_response(500)
                self.end_headers()
                self.wfile.write(str(e).encode())

    def process_delivery(self, data):
        kind = data.get("kind")
        payload = data.get("payload")
        virtual_now = data.get("virtual_now")
        
        if kind == "ticket.created":
            return self.handle_ticket_created(payload, virtual_now)
        elif kind == "approval.decided":
            return self.handle_approval_decided(payload)
        else:
            return {"status": "handled", "summary": f"Ignored unknown event kind: {kind}"}

    def load_config(self):
        mold_path = os.environ.get("MOLD_PATH", "mold.json")
        try:
            with open(mold_path) as f:
                mold = json.load(f)
        except:
            mold = {"rules": [], "params": {}}
        
        config = {
            "approval_limit": mold.get("params", {}).get("approval_limit", 250) * 100,
            "r2_bonus": 0.0,
            "r2_fee": 600,
            "r4_returns_limit": 3,
            "r4_days": 90,
            "r1_days": 30,
            "r2_days": 60
        }
        
        changes_json = os.environ.get("CHANGE_RULES", "[]")
        try:
            changes = json.loads(changes_json)
            for change in changes:
                if "approval_limit" in change:
                    config["approval_limit"] = change["approval_limit"] * 100
                for rule_change in change.get("rules", []):
                    if "R2" in rule_change.get("replaces", []):
                        config["r2_bonus"] = 0.10
        except:
            pass
            
        return config

    def get_int(self, text, pattern, default):
        match = re.search(pattern, text)
        return int(match.group(1)) if match else default

    def handle_ticket_created(self, payload, virtual_now):
        ticket_id = payload.get("ticket_id")
        order_id = payload.get("order_id")
        
        ticket = world.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        if ticket.get("merged_into"):
            return {"status": "handled", "summary": "Ticket merged, ignoring."}

        customer_id = ticket.get("customer")
        order_id = order_id or ticket.get("order_id")
        
        if not order_id:
            order_id = self.find_order_id(ticket, customer_id)
            
        if not order_id:
            # R5: missing order id
            world.call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "text": "Could you please provide your order ID? (R5, Policy section 6)",
                "idempotency_key": f"reply_r5_{ticket_id}"
            })
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "waiting_on_customer",
                "idempotency_key": f"status_r5_{ticket_id}"
            })
            return {"status": "handled", "summary": "Asked for missing order ID (R5)."}

        order = world.call("payments_get_order", {"order_id": order_id})
        if not order:
             return {"status": "handled", "summary": f"Order {order_id} not found."}
        
        # Load config
        config = self.load_config()
        
        # R4: Escalation
        if order.get("dispute_open"):
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_r4_dispute_{ticket_id}"
            })
            world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "text": "Escalated because the order has an open payment dispute. (R4, Policy section 5)",
                "idempotency_key": f"note_r4_dispute_{ticket_id}"
            })
            return {"status": "handled", "summary": "Escalated due to open payment dispute (R4)."}
        
        returns_history = world.call("helpdesk_customer_returns", {"customer": customer_id, "days": config["r4_days"]})
        if len(returns_history.get("returns", [])) > config["r4_returns_limit"]:
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_r4_returns_{ticket_id}"
            })
            world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "text": f"Escalated because the customer made more than {config['r4_returns_limit']} returns in the last {config['r4_days']} days. (R4, Policy section 5)",
                "idempotency_key": f"note_r4_returns_{ticket_id}"
            })
            return {"status": "handled", "summary": "Escalated due to high return count (R4)."}

        # Identify items
        items_to_process = self.identify_items(ticket, order)
        if not items_to_process:
            if any(word in ticket.get("text", "").lower() for word in ["return", "refund", "credit"]):
                items_to_process = [{"line_id": l["line_id"]} for l in order.get("lines", []) if (l.get("paid", 0) - l.get("refunded", 0)) > 0]

        if not items_to_process:
            return {"status": "handled", "summary": "No returnable items identified in ticket."}

        results = []
        rule_ids_used = set()
        delivered_on = order.get("delivered_on")
        diff = date_diff(virtual_now, delivered_on)
        
        for item in items_to_process:
            line_id = item.get("line_id")
            line = next((l for l in order.get("lines", []) if l["line_id"] == line_id), None)
            if not line: continue
            
            remaining_paid = line.get("paid", 0) - line.get("refunded", 0)
            if remaining_paid <= 0:
                continue

            if diff <= config["r1_days"]:
                # R1: Full refund
                amount = remaining_paid
                rule_ids_used.add("R1")
                if amount > config["approval_limit"]: # R3: approval limit
                    rule_ids_used.add("R3")
                    res_appr = world.call("teamchat_request_approval", {
                        "channel": "refund-approvals",
                        "subject": ticket_id,
                        "amount": amount,
                        "reason": f"Refund for {line.get('name')} (R1, R3, Policy 2, Policy section 4)",
                        "idempotency_key": f"approval_{ticket_id}_{line_id}"
                    })
                    save_pending_approval(res_appr["approval_id"], ticket_id, order_id, line_id, amount, "R1, R3", "Policy 2: full refunds within 30 days of delivery. Policy section 4: approval required.")
                    results.append(f"Requested approval for refund of {line_id}")
                else:
                    world.call("payments_refund", {
                        "order_id": order_id,
                        "line_id": line_id,
                        "amount": amount,
                        "reason": f"Return within {config['r1_days']} days. (R1, Policy 2)",
                        "idempotency_key": f"refund_{ticket_id}_{line_id}"
                    })
                    world.call("payments_label", {
                        "order_id": order_id,
                        "line_id": line_id,
                        "free": True,
                        "idempotency_key": f"label_{ticket_id}_{line_id}"
                    })
                    world.call("helpdesk_reply", {
                        "ticket_id": ticket_id,
                        "text": f"We have issued a full refund for {line.get('name')}. (R1, Policy 2)",
                        "idempotency_key": f"reply_r1_{ticket_id}_{line_id}"
                    })
                    results.append(f"Refunded {line_id}")
            elif diff <= config["r2_days"]:
                # R2: Store credit
                rule_ids_used.add("R2")
                base_credit = remaining_paid - config["r2_fee"]
                if base_credit < 0: base_credit = 0
                amount = int(base_credit * (1 + config["r2_bonus"]))
                
                world.call("payments_credit", {
                    "order_id": order_id,
                    "line_id": line_id,
                    "amount": amount,
                    "customer": customer_id,
                    "reason": f"Return {config['r1_days']+1}-{config['r2_days']} days after delivery. (R2, Policy section 3)",
                    "idempotency_key": f"credit_{ticket_id}_{line_id}"
                })
                world.call("payments_label", {
                    "order_id": order_id,
                    "line_id": line_id,
                    "free": False,
                    "idempotency_key": f"label_{ticket_id}_{line_id}"
                })
                bonus_text = f" (including a {int(config['r2_bonus']*100)}% bonus)" if config["r2_bonus"] > 0 else ""
                world.call("helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "text": f"We have issued store credit of ${amount/100:.2f}{bonus_text} for {line.get('name')}, after the ${config['r2_fee']/100:.2f} label fee. (R2, Policy section 3)",
                    "idempotency_key": f"reply_r2_{ticket_id}_{line_id}"
                })
                results.append(f"Credited {line_id}")
            else:
                world.call("helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "text": f"This item is outside our {config['r2_days']}-day return window. (R2, Policy section 3)",
                    "idempotency_key": f"reply_late_{ticket_id}_{line_id}"
                })
                results.append(f"Item {line_id} too late")

        if results and not has_pending_approvals(ticket_id):
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "solved",
                "idempotency_key": f"status_solved_{ticket_id}"
            })
        
        summary_rules = f" ({', '.join(sorted(list(rule_ids_used)))})" if rule_ids_used else ""
        summary = ", ".join(results) + summary_rules if results else "No action taken."
        return {"status": "handled", "summary": summary}

    def handle_approval_decided(self, payload):
        approval_id = payload.get("approval_id")
        decision = payload.get("decision")
        pending = get_pending_approval(approval_id)
        if not pending:
            return {"status": "handled", "summary": f"Approval {approval_id} not found."}
        ticket_id, order_id, line_id, amount, rule_id, policy_text = pending["ticket_id"], pending["order_id"], pending["line_id"], pending["amount"], pending["rule_id"], pending["policy_text"]
        if decision == "approved":
            world.call("payments_refund", {"order_id": order_id, "line_id": line_id, "amount": amount, "reason": f"Approved return. ({rule_id}, {policy_text})", "idempotency_key": f"refund_appr_{approval_id}"})
            world.call("payments_label", {"order_id": order_id, "line_id": line_id, "free": True, "idempotency_key": f"label_appr_{approval_id}"})
            world.call("helpdesk_reply", {"ticket_id": ticket_id, "text": f"Your refund of ${amount/100:.2f} has been approved and issued. ({rule_id}, {policy_text})", "idempotency_key": f"reply_appr_{approval_id}"})
            summary = f"Refund of ${amount/100:.2f} issued after approval ({rule_id})."
        else:
            world.call("helpdesk_reply", {"ticket_id": ticket_id, "text": f"Your refund request was not approved by our team. (R3, Policy section 4)", "idempotency_key": f"reply_rej_{approval_id}"})
            summary = f"Refund rejected by team ({rule_id})."
        delete_pending_approval(approval_id)
        if not has_pending_approvals(ticket_id):
            world.call("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": f"status_solved_appr_{approval_id}"})
        return {"status": "handled", "summary": summary}

    def find_order_id(self, ticket, customer_id):
        text = ticket.get("text", "")
        match = re.search(r"order\s*#?\s*(\d+)", text, re.IGNORECASE)
        if match: return match.group(1)
        try:
            orders = world.call("payments_find_orders", {"query": customer_id})
            if orders.get("order_ids") and len(orders["order_ids"]) == 1: return orders["order_ids"][0]
        except: pass
        return None

    def identify_items(self, ticket, order):
        purpose = "identify_return_items"
        lines_info = "\n".join([f"ID: {l['line_id']}, SKU: {l['sku']}, Name: {l['name']}, Paid: {l['paid']}" for l in order.get("lines", [])])
        messages = [{"role": "system", "content": "Identify item line_ids the customer wants to return. Return JSON with 'items' key: list of {'line_id'}."}, {"role": "user", "content": f"Ticket Text: {ticket.get('text')}\n\nOrder Lines:\n{lines_info}"}]
        res = call_model(purpose, messages, json_mode=True, required=["items"])
        if res and "items" in res: return res["items"]
        return []

def run():
    global world, db_conn
    port = int(os.environ.get("PORT", 8000))
    world = Client(os.environ["WORLD_URL"], os.environ["APP_TOKEN"])
    db_conn = init_db()
    httpd = http.server.HTTPServer(('', port), Handler)
    httpd.serve_forever()

if __name__ == '__main__':
    run()
