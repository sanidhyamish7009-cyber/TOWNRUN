import base64
import importlib
import io
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from PIL import Image


IST = ZoneInfo("Asia/Kolkata")


class TownRunFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["TOWNRUN_DB"] = str(Path(self.tmp.name) / "test.db")
        os.environ["TOWNRUN_UPLOAD_DIR"] = str(Path(self.tmp.name) / "bills")
        os.environ["TOWNRUN_ADMIN_EMAIL"] = "operator@example.com"
        os.environ["TOWNRUN_ADMIN_PASSWORD"] = "strong-demo-password"
        os.environ["TOWNRUN_MAX_DAILY_DELIVERIES"] = "5"
        import app
        self.mod = importlib.reload(app)
        self.client_context = TestClient(self.mod.app)
        self.operator = self.client_context.__enter__()
        self.set_time(16, 0)
        self.login(self.operator, "operator@example.com", "strong-demo-password")
        self.grocery_a = self.shop("Fruit A", "grocery", "a@example.com")
        self.grocery_b = self.shop("Fruit B", "grocery", "b@example.com")
        self.restaurant_a = self.shop("Food A", "restaurant", "fa@example.com")
        self.restaurant_b = self.shop("Food B", "restaurant", "fb@example.com")
        self.student = TestClient(self.mod.app)
        r = self.student.post("/api/register", json={"name":"Rahul", "email":"rahul@example.com",
             "phone":"9999999999", "password":"student-password"})
        self.assertEqual(r.status_code, 200, r.text)
        self.login(self.student, "rahul@example.com", "student-password")
        self.a = TestClient(self.mod.app); self.login(self.a, "a@example.com", "vendor-password")
        self.b = TestClient(self.mod.app); self.login(self.b, "b@example.com", "vendor-password")
        self.fa = TestClient(self.mod.app); self.login(self.fa, "fa@example.com", "vendor-password")
        self.fb = TestClient(self.mod.app); self.login(self.fb, "fb@example.com", "vendor-password")

    def tearDown(self):
        self.operator.close()
        self.tmp.cleanup()

    def set_time(self, hour, minute):
        fixed = datetime(2026, 12, 12, hour, minute, tzinfo=IST)
        self.mod.app.state.clock = lambda: fixed

    def login(self, client, email, password):
        r = client.post("/api/login", json={"email":email,"password":password})
        self.assertEqual(r.status_code, 200, r.text)

    def shop(self, name, kind, email):
        r = self.operator.post("/api/operator/shops", json={"name":name,"kind":kind,
            "vendor_name":name+" owner", "vendor_email":email,
            "vendor_phone":"9999999999", "vendor_password":"vendor-password"})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["shop_id"]

    def groceries(self, preferred=None):
        r = self.student.post("/api/student/groceries", json={"meeting_spot":"hostel gate",
            "items":[{"item_name":"guava","quantity":"2 kg","estimated_grams":2000,
                      "preferred_shop_id":preferred}]})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["delivery_id"]

    def test_atomic_claim_and_vendor_invisibility(self):
        delivery = self.groceries()
        self.set_time(17, 30)
        item = self.a.get("/api/vendor/queue").json()["open"][0]
        self.assertEqual(self.b.get("/api/vendor/queue").json()["open"][0]["id"], item["id"])
        payload = {"price_rupees":120,"actual_grams":2000}
        with ThreadPoolExecutor(max_workers=2) as pool:
            future_a = pool.submit(self.a.post, f"/api/vendor/items/{item['id']}/claim", json=payload)
            future_b = pool.submit(self.b.post, f"/api/vendor/items/{item['id']}/claim", json=payload)
            results = [future_a.result(), future_b.result()]
        self.assertEqual(sorted(r.status_code for r in results), [200, 404])
        self.assertEqual(self.a.get("/api/vendor/queue").json()["open"], [])
        self.assertEqual(self.b.get("/api/vendor/queue").json()["open"], [])
        winner = self.a if results[0].status_code == 200 else self.b
        loser = self.b if winner is self.a else self.a
        self.assertEqual(len(winner.get("/api/vendor/queue").json()["mine"]), 1)
        self.assertEqual(loser.get("/api/vendor/queue").json()["mine"], [])
        self.assertEqual(loser.post(f"/api/vendor/items/{item['id']}/claim", json=payload).status_code, 404)
        manifest = self.operator.get("/api/operator/manifest").json()["deliveries"]
        self.assertEqual(manifest[0]["id"], delivery)
        self.assertIn(manifest[0]["items"][0]["claimed_shop_id"], (self.grocery_a, self.grocery_b))

    def test_open_vendor_screen_gets_claim_notice(self):
        self.groceries()
        self.set_time(17, 30)
        item = self.a.get("/api/vendor/queue").json()["open"][0]
        with self.b.websocket_connect("/ws/vendor") as socket:
            claimed = self.a.post(f"/api/vendor/items/{item['id']}/claim",
                json={"price_rupees":120,"actual_grams":2000})
            self.assertEqual(claimed.status_code, 200)
            self.assertEqual(socket.receive_json(), {"event":"queue_changed"})
        self.assertEqual(self.b.get("/api/vendor/queue").json()["open"], [])

    def test_specific_shop_and_cutoffs(self):
        self.groceries(preferred=self.grocery_b)
        self.set_time(17, 15)
        self.assertEqual(self.a.get("/api/vendor/queue").json()["open"], [])
        item = self.b.get("/api/vendor/queue").json()["open"][0]
        self.assertEqual(self.a.post(f"/api/vendor/items/{item['id']}/claim",
                         json={"price_rupees":20,"actual_grams":1000}).status_code, 404)
        self.set_time(18, 0)
        self.assertEqual(self.b.post(f"/api/vendor/items/{item['id']}/claim",
                         json={"price_rupees":20,"actual_grams":1000}).status_code, 409)
        next_day = self.student.post("/api/student/groceries", json={"meeting_spot":"hostel gate",
             "items":[{"item_name":"apple","quantity":"1 kg","estimated_grams":1000}]})
        self.assertEqual(next_day.status_code, 200)
        self.assertEqual(next_day.json()["service_date"], "2026-12-13")

    def test_two_restaurant_bills_one_delivery_and_private_images(self):
        food = self.student.post("/api/student/food", json={"meeting_spot":"hostel gate"})
        self.assertEqual(food.status_code, 200, food.text)
        did = food.json()["delivery_id"]
        image = Image.new("RGB", (40, 40), "white")
        out = io.BytesIO(); image.save(out, format="PNG")
        encoded = base64.b64encode(out.getvalue()).decode()
        for shop_id in (self.restaurant_a, self.restaurant_b):
            r = self.student.post(f"/api/student/food/{did}/bills", json={
                "shop_id":shop_id,"order_ref":f"ORDER-{shop_id}","estimated_grams":1000,
                "image_data":"data:image/png;base64,"+encoded})
            self.assertEqual(r.status_code, 200, r.text)
        deliveries = self.student.get("/api/student/deliveries").json()
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(len(deliveries[0]["bills"]), 2)
        self.assertEqual(deliveries[0]["delivery_fee_rupees"], 30)
        bill_a, bill_b = deliveries[0]["bills"]
        self.assertEqual(self.fa.get(f"/api/bills/{bill_b['id']}/image").status_code, 404)
        self.assertEqual(self.fa.get(f"/api/bills/{bill_a['id']}/image").status_code, 200)
        self.assertEqual(self.a.get(f"/api/bills/{bill_a['id']}/image").status_code, 404)
        self.assertEqual(len(self.fa.get("/api/vendor/queue").json()["bills"]), 1)
        self.assertEqual(len(self.fb.get("/api/vendor/queue").json()["bills"]), 1)
        self.assertEqual(self.fa.post(f"/api/vendor/bills/{bill_b['id']}/confirm",
                         json={"actual_grams":1000}).status_code, 404)
        self.assertEqual(self.fa.post(f"/api/vendor/bills/{bill_a['id']}/confirm",
                         json={"actual_grams":1000}).status_code, 200)

    def test_one_route_capacity(self):
        for _ in range(5):
            r = self.student.post("/api/student/food", json={"meeting_spot":"hostel gate"})
            self.assertEqual(r.status_code, 200)
        full = self.student.post("/api/student/food", json={"meeting_spot":"hostel gate"})
        self.assertEqual(full.status_code, 409)

    def test_after_six_reserves_next_day_and_accepts_bill(self):
        self.set_time(18, 10)
        food = self.student.post("/api/student/food", json={"meeting_spot":"hostel gate"})
        self.assertEqual(food.status_code, 200)
        self.assertEqual(food.json()["service_date"], "2026-12-13")
        image = Image.new("RGB", (40, 40), "white")
        out = io.BytesIO(); image.save(out, format="PNG")
        uploaded = self.student.post(f"/api/student/food/{food.json()['delivery_id']}/bills", json={
            "shop_id":self.restaurant_a,"order_ref":"TOMORROW-1","estimated_grams":1000,
            "image_data":base64.b64encode(out.getvalue()).decode()})
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        self.assertEqual(self.fa.get("/api/vendor/queue").json()["bills"], [])

    def test_admin_cutoffs_change_booking_and_claim_window(self):
        day = "2026-12-12"
        self.assertEqual(self.student.put(f"/api/operator/settings/{day}", json={
            "grocery_cutoff":"16:30","food_cutoff":"17:30","capacity":2}).status_code, 403)
        saved = self.operator.put(f"/api/operator/settings/{day}", json={
            "grocery_cutoff":"16:30","food_cutoff":"17:30","capacity":2})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.operator.get(f"/api/operator/settings/{day}").json()["grocery_cutoff"], "16:30")
        before = self.groceries()
        self.set_time(16, 20)
        food = self.student.post("/api/student/food", json={"meeting_spot":"hostel gate"})
        self.assertEqual(food.status_code, 200)
        self.assertEqual(food.json()["service_date"], day)
        self.assertEqual(self.student.post("/api/student/food", json={"meeting_spot":"hostel gate"}).status_code, 409)
        self.set_time(16, 40)
        queued = self.a.get("/api/vendor/queue").json()["open"]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["delivery_id"], before)
        next_grocery = self.student.post("/api/student/groceries", json={"meeting_spot":"hostel gate",
            "items":[{"item_name":"orange","quantity":"1 kg","estimated_grams":1000}]})
        self.assertEqual(next_grocery.json()["service_date"], "2026-12-13")
        self.set_time(17, 30)
        next_food = self.student.post("/api/student/food", json={"meeting_spot":"hostel gate"})
        self.assertEqual(next_food.json()["service_date"], "2026-12-13")
        manifest = self.operator.get(f"/api/operator/manifest?day={day}").json()
        self.assertEqual(manifest["capacity"], 2)
        self.assertEqual(len(manifest["deliveries"]), 2)

    def test_admin_override_and_audit_preserve_vendor_scope(self):
        self.groceries()
        self.set_time(17, 15)
        item_id = self.a.get("/api/vendor/queue").json()["open"][0]["id"]
        self.assertEqual(self.a.post(f"/api/vendor/items/{item_id}/claim",
            json={"price_rupees":120,"actual_grams":2000}).status_code, 200)
        changed = self.operator.post(f"/api/operator/items/{item_id}/override", json={
            "shop_id":self.grocery_b,"price_rupees":110,"actual_grams":2000,
            "reason":"First shop cannot supply"})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(self.a.get("/api/vendor/queue").json()["mine"], [])
        self.assertEqual(self.b.get("/api/vendor/queue").json()["mine"][0]["id"], item_id)
        self.assertEqual(self.a.post(f"/api/vendor/items/{item_id}/claim",
            json={"price_rupees":120,"actual_grams":2000}).status_code, 404)
        released = self.operator.post(f"/api/operator/items/{item_id}/override", json={
            "shop_id":None,"reason":"Second shop also out of stock"})
        self.assertEqual(released.status_code, 200)
        self.assertEqual(len(self.a.get("/api/vendor/queue").json()["open"]), 1)
        actions = [x["action"] for x in self.operator.get("/api/operator/activity").json()]
        self.assertGreaterEqual(actions.count("claim_override"), 2)
        self.assertIn("grocery_claimed", actions)

    def test_admin_manifest_settlement_and_cancellation(self):
        did = self.groceries()
        paid = self.operator.post(f"/api/operator/deliveries/{did}/money", json={
            "kind":"shop_paid","amount_rupees":150,"note":"Shop receipt 44"})
        self.assertEqual(paid.status_code, 200, paid.text)
        manifest = self.operator.get("/api/operator/manifest").json()
        self.assertEqual(manifest["summary"]["shop_paid_paise"], 15000)
        self.assertEqual(manifest["deliveries"][0]["shop_paid_paise"], 15000)
        collected = self.operator.post(f"/api/operator/deliveries/{did}/money", json={
            "kind":"student_collected","amount_rupees":180,"note":"UPI reference 45"})
        self.assertEqual(collected.status_code, 200)
        cancelled = self.operator.post(f"/api/operator/deliveries/{did}/cancel", json={
            "reason":"Student requested cancellation"})
        self.assertEqual(cancelled.status_code, 200)
        self.set_time(17, 10)
        self.assertEqual(self.a.get("/api/vendor/queue").json()["open"], [])
        self.assertEqual(self.operator.get("/api/operator/manifest").json()["summary"]["cancelled"], 1)

    def test_cancelled_food_bill_disappears_from_restaurant_queue(self):
        food = self.student.post("/api/student/food", json={"meeting_spot":"hostel gate"})
        did = food.json()["delivery_id"]
        image = Image.new("RGB", (40, 40), "white")
        out = io.BytesIO(); image.save(out, format="PNG")
        bill = self.student.post(f"/api/student/food/{did}/bills", json={
            "shop_id":self.restaurant_a,"order_ref":"CANCEL-1","estimated_grams":500,
            "image_data":base64.b64encode(out.getvalue()).decode()})
        self.assertEqual(bill.status_code, 200)
        bill_id = self.fa.get("/api/vendor/queue").json()["bills"][0]["id"]
        self.assertEqual(self.operator.post(f"/api/operator/deliveries/{did}/cancel",
            json={"reason":"Student cancelled this group"}).status_code, 200)
        self.assertEqual(self.fa.get("/api/vendor/queue").json()["bills"], [])
        self.assertEqual(self.fa.post(f"/api/vendor/bills/{bill_id}/confirm",
            json={"actual_grams":500}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
