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
    conn.execute("CREATE TABLE IF NOT EXISTS pending_approvals (approval_id TEXT PRIMARY KEY, ticket_id TEXT, order_id TEXT, line_id TEXT, amount INTEGER, rule_id TEXT, policy_text TEXT, type TEXT)")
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

def save_pending_approval(approval_id, ticket_id, order_id, line_id, amount, rule_id, policy_text, type="refund"):
    db_conn.execute("INSERT INTO pending_approvals (approval_id, ticket_id, order_id, line_id, amount, rule_id, policy_text, type) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (approval_id, ticket_id, order_id, line_id, amount, rule_id, policy_text, type))
    db_conn.commit()

def get_pending_approval(approval_id):
    cursor = db_conn.cursor()
    cursor.execute("SELECT ticket_id, order_id, line_id, amount, rule_id, policy_text, type FROM pending_approvals WHERE approval_id = ?", (approval_id,))
    row = cursor.fetchone()
    if row:
        return {
            "ticket_id": row[0],
            "order_id": row[1],
            "line_id": row[2],
            "amount": row[3],
            "rule_id": row[4],
            "policy_text": row[5],
            "type": row[6]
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
    if not delivered_on:
        return 9999
    try:
        d1 = datetime.date.fromisoformat(virtual_now.split('T')[0])
        d2 = datetime.date.fromisoformat(delivered_on.split('T')[0])
        return (d1 - d2).days
    except Exception as e:
        return 9999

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
                self.wfile.write(json.dumps({"status": "deferred", "summary": str(e)}).encode())

    def process_delivery(self, data):
        kind = data.get("kind")
        payload = data.get("payload")
        virtual_now = data.get("virtual_now")
        
        try:
            if kind == "ticket.created":
                return self.handle_ticket_created(payload, virtual_now)
            elif kind == "approval.decided":
                return self.handle_approval_decided(payload)
            else:
                return {"status": "handled", "summary": f"Ignored unknown event kind: {kind}"}
        except MCPError as e:
            return {"status": "deferred", "summary": f"MCP Error: {e}"}
        except Exception as e:
            traceback.print_exc()
            return {"status": "deferred", "summary": f"Error: {e}"}

    def load_config(self):
        # Default from mold.json
        config = {
            "approval_limit": 25000, # cents
            "r2_bonus": 0.0,
            "r2_fee": 600,
            "r4_returns_limit": 3,
            "r4_days": 90,
            "r1_days": 30,
            "r2_days": 60
        }
        
        # Override with CHANGE_RULES
        changes_json = os.environ.get("CHANGE_RULES", "[]")
        try:
            changes = json.loads(changes_json)
            for change in changes:
                if "approval_limit" in change:
                    config["approval_limit"] = int(change["approval_limit"] * 100)
                for rule_change in change.get("rules", []):
                    if "R2" in rule_change.get("replaces", []):
                        config["r2_bonus"] = 0.10
        except Exception as e:
            print(f"Error loading changes: {e}")
            
        return config

    def handle_ticket_created(self, payload, virtual_now):
        ticket_id = payload.get("ticket_id")
        res = world.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        if not res.get("ok"):
            return {"status": "handled", "summary": f"Ticket {ticket_id} not found."}
        if res.get("data", {}).get("status") == "unavailable":
             return {"status": "deferred", "summary": f"Ticket {ticket_id} is unavailable."}
        ticket = res.get("data", {})
        
        if ticket.get("merged_into"):
            return {"status": "handled", "summary": f"Ticket {ticket_id} merged, ignoring."}

        customer_id = ticket.get("customer")
        if not customer_id:
            return {"status": "handled", "summary": "Ticket missing customer ID."}
            
        order_id = payload.get("order_id") or ticket.get("order_id")
        
        if not order_id:
            order_id = self.find_order_id(ticket, customer_id)
            
        if not order_id:
            # R5: If a return request lacks an order ID, ask for it and set status to waiting_on_customer.
            world.call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "text": "I'd be happy to help with that. Could you please provide your order ID? Policy section 6.",
                "idempotency_key": f"reply_r5_{ticket_id}"
            })
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "waiting_on_customer",
                "idempotency_key": f"status_r5_{ticket_id}"
            })
            return {"status": "handled", "summary": "Asked for order ID (R5) rests on Policy section 6."}

        res = world.call("payments_get_order", {"order_id": str(order_id)})
        if not res.get("ok"):
             return {"status": "handled", "summary": f"Order {order_id} not found."}
        if res.get("data", {}).get("status") == "unavailable":
             return {"status": "deferred", "summary": f"Order {order_id} is unavailable."}
        order = res.get("data", {})
        
        config = self.load_config()
        
        # R4: Escalation
        # Open payment dispute
        if order.get("dispute_open"):
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_r4_dispute_{ticket_id}"
            })
            world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "text": "Escalated because the order has an open payment dispute. Policy section 5.",
                "idempotency_key": f"note_r4_dispute_{ticket_id}"
            })
            return {"status": "handled", "summary": "Escalated due to open payment dispute (R4) rests on Policy section 5."}
        
        # More than 3 returns in last 90 days
        res = world.call("helpdesk_customer_returns", {"customer": str(customer_id), "days": int(config["r4_days"])})
        if not res.get("ok"):
             raise MCPError(f"helpdesk_customer_returns failed: {res.get('error')}")
        if res.get("data", {}).get("status") == "unavailable":
             return {"status": "deferred", "summary": "Customer returns history is unavailable."}
        returns_history = res.get("data", {})
        
        if len(returns_history.get("returns", [])) > config["r4_returns_limit"]:
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "with_person",
                "idempotency_key": f"status_r4_returns_{ticket_id}"
            })
            world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "text": f"Escalated because the customer made more than {config['r4_returns_limit']} returns in the last {config['r4_days']} days. Policy section 5.",
                "idempotency_key": f"note_r4_returns_{ticket_id}"
            })
            return {"status": "handled", "summary": f"Escalated due to high return count (R4) rests on Policy section 5."}

        # Item identification
        items_to_process = self.identify_items(ticket, order)
        if not items_to_process:
            return {"status": "handled", "summary": "No items to return found in ticket."}

        replies = []
        rule_ids_used = set()
        actions_taken = []
        pending_approvals_count = 0
        
        delivered_on = order.get("delivered_on")
        diff = date_diff(virtual_now, delivered_on)
        
        for item in items_to_process:
            line_id = item.get("line_id")
            line = next((l for l in order.get("lines", []) if l["line_id"] == line_id), None)
            if not line:
                continue
            
            remaining_paid = line.get("paid", 0) - line.get("refunded", 0)
            if remaining_paid <= 0:
                continue

            if diff <= config["r1_days"]:
                # R1: Full refund within 30 days
                amount = remaining_paid
                rule_ids_used.add("R1")
                if amount > config["approval_limit"]:
                    # R3: Approval required
                    rule_ids_used.add("R3")
                    res_appr = world.call("teamchat_request_approval", {
                        "channel": "refund-approvals",
                        "subject": ticket_id,
                        "amount": amount,
                        "reason": f"Full refund for {line.get('name')} (Policy 2: full refunds within 30 days of delivery, Policy section 4).",
                        "idempotency_key": f"appr_r1_{ticket_id}_{line_id}"
                    })
                    if res_appr.get("ok"):
                        save_pending_approval(res_appr["data"]["approval_id"], ticket_id, order_id, line_id, amount, "R1, R3", "Policy 2: full refunds within 30 days of delivery, Policy section 4.", type="refund")
                        actions_taken.append(f"Requested approval for refund of {line.get('name')}")
                        pending_approvals_count += 1
                else:
                    world.call("payments_refund", {"order_id": order_id, "line_id": line_id, "amount": amount, "reason": "Full refund within 30 days (Policy 2: full refunds within 30 days of delivery).", "idempotency_key": f"refund_{ticket_id}_{line_id}"})
                    world.call("payments_label", {"order_id": order_id, "line_id": line_id, "free": True, "idempotency_key": f"label_{ticket_id}_{line_id}"})
                    replies.append(f"We've issued a full refund for {line.get('name')}. Policy 2: full refunds within 30 days of delivery.")
                    actions_taken.append(f"Refunded {line.get('name')}")
            elif diff <= config["r2_days"]:
                # R2: Store credit between 31 and 60 days
                rule_ids_used.add("R2")
                # (original payment minus a $6 label fee) plus a 10% bonus on that amount
                base = remaining_paid - config["r2_fee"]
                if base < 0: base = 0
                amount = int(base * (1 + config["r2_bonus"]))
                
                if amount > config["approval_limit"]:
                    # R3: Approval required
                    rule_ids_used.add("R3")
                    res_appr = world.call("teamchat_request_approval", {
                        "channel": "refund-approvals",
                        "subject": ticket_id,
                        "amount": amount,
                        "reason": f"Store credit for {line.get('name')} (Policy section 3, Policy section 4).",
                        "idempotency_key": f"appr_r2_{ticket_id}_{line_id}"
                    })
                    if res_appr.get("ok"):
                        save_pending_approval(res_appr["data"]["approval_id"], ticket_id, order_id, line_id, amount, "R2, R3", "Policy section 3., Policy section 4.", type="credit")
                        actions_taken.append(f"Requested approval for credit of {line.get('name')}")
                        pending_approvals_count += 1
                else:
                    world.call("payments_credit", {"order_id": order_id, "line_id": line_id, "amount": amount, "customer": customer_id, "reason": "Store credit 31-60 days (Policy section 3.).", "idempotency_key": f"credit_{ticket_id}_{line_id}"})
                    world.call("payments_label", {"order_id": order_id, "line_id": line_id, "free": False, "idempotency_key": f"label_{ticket_id}_{line_id}"})
                    replies.append(f"We've issued store credit for {line.get('name')}. Policy section 3.")
                    actions_taken.append(f"Credited {line.get('name')}")
            else:
                replies.append(f"The item {line.get('name')} is outside the 60-day return window. Policy section 3.")
                actions_taken.append(f"Denied late return for {line.get('name')}")

        if replies:
            world.call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "text": "\n".join(replies),
                "idempotency_key": f"reply_final_{ticket_id}"
            })
        
        if actions_taken:
            if pending_approvals_count == 0:
                world.call("helpdesk_set_status", {
                    "ticket_id": ticket_id,
                    "status": "solved",
                    "idempotency_key": f"status_solved_{ticket_id}"
                })
            
            summary = ", ".join(actions_taken) + " (" + ", ".join(sorted(list(rule_ids_used))) + ")"
            return {"status": "handled", "summary": summary}
        
        return {"status": "handled", "summary": "No action taken."}

    def handle_approval_decided(self, payload):
        approval_id = payload.get("approval_id")
        decision = payload.get("decision")
        pending = get_pending_approval(approval_id)
        if not pending:
            return {"status": "handled", "summary": "Approval session not found."}
        
        ticket_id = pending["ticket_id"]
        order_id = pending["order_id"]
        line_id = pending["line_id"]
        amount = pending["amount"]
        rule_id = pending["rule_id"]
        policy_text = pending["policy_text"]
        type_ = pending["type"]
        
        res = world.call("helpdesk_get_ticket", {"ticket_id": ticket_id})
        if not res.get("ok"):
             return {"status": "handled", "summary": "Ticket not found during approval handling."}
        if res.get("data", {}).get("status") == "unavailable":
             return {"status": "deferred", "summary": f"Ticket {ticket_id} is unavailable."}
        ticket = res.get("data", {})
        customer_id = ticket.get("customer")
        
        if decision == "approved":
            if type_ == "refund":
                world.call("payments_refund", {"order_id": order_id, "line_id": line_id, "amount": amount, "reason": f"Approved refund: {policy_text}", "idempotency_key": f"refund_appr_{approval_id}"})
                world.call("payments_label", {"order_id": order_id, "line_id": line_id, "free": True, "idempotency_key": f"label_appr_{approval_id}"})
                reply_text = f"Your refund of ${amount/100:.2f} has been approved. {policy_text}."
            else:
                world.call("payments_credit", {"order_id": order_id, "line_id": line_id, "amount": amount, "customer": customer_id, "reason": f"Approved credit: {policy_text}", "idempotency_key": f"credit_appr_{approval_id}"})
                world.call("payments_label", {"order_id": order_id, "line_id": line_id, "free": False, "idempotency_key": f"label_appr_{approval_id}"})
                reply_text = f"Your store credit of ${amount/100:.2f} has been approved. {policy_text}."
            
            world.call("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": f"reply_appr_{approval_id}"})
            summary = f"Handled approval: {decision} for {type_} ({rule_id})."
        else:
            world.call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "text": "Your request was not approved. Policy section 4.",
                "idempotency_key": f"reply_appr_{approval_id}"
            })
            summary = f"Handled approval: {decision} for {type_} ({rule_id})."

        delete_pending_approval(approval_id)
        
        if not has_pending_approvals(ticket_id):
            world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "solved",
                "idempotency_key": f"status_solved_appr_{approval_id}"
            })
            
        return {"status": "handled", "summary": summary}

    def find_order_id(self, ticket, customer_id):
        text = ticket.get("text", "")
        match = re.search(r"order\s*#?\s*([a-zA-Z0-9\-_]+)", text, re.IGNORECASE)
        if match:
            return match.group(1)
        
        if customer_id:
            try:
                res = world.call("payments_find_orders", {"query": str(customer_id)})
                if res.get("ok"):
                    order_ids = res.get("data", {}).get("order_ids", [])
                    if len(order_ids) == 1:
                        return order_ids[0]
            except:
                pass
        return None

    def identify_items(self, ticket, order):
        text = ticket.get("text", "").lower()
        lines = order.get("lines", [])
        
        if any(keyword in text for keyword in ["return all", "return the whole order", "everything", "refund all", "refund everything"]):
            return [{"line_id": l["line_id"]} for l in lines]
            
        purpose = "identify_return_items"
        lines_desc = "\n".join([f"- {l['line_id']}: {l['sku']} {l['name']}" for l in lines])
        messages = [
            {"role": "system", "content": "Return a JSON object with a key 'items' containing a list of objects with 'line_id' for each item the customer wants to return. If they want to return everything, list all IDs. If you can't tell, return an empty list."},
            {"role": "user", "content": f"Ticket text: {ticket.get('text')}\nOrder lines:\n{lines_desc}"}
        ]
        res = call_model(purpose, messages, json_mode=True, required=["items"])
        if res and res.get("items"):
            return res["items"]
            
        if any(kw in text for kw in ["return", "refund", "credit", "back"]):
            if len(lines) == 1:
                return [{"line_id": lines[0]["line_id"]}]
            
            identified = []
            for l in lines:
                if l['name'].lower() in text or l['sku'].lower() in text:
                    identified.append({"line_id": l["line_id"]})
            if identified:
                return identified
            return [{"line_id": l["line_id"]} for l in lines]
        return []

def run():
    global world, db_conn
    port = int(os.environ.get("PORT", 8000))
    world = Client(os.environ["WORLD_URL"], os.environ["APP_TOKEN"])
    db_conn = init_db()
    http.server.HTTPServer(('', port), Handler).serve_forever()

if __name__ == '__main__':
    run()
