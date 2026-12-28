import base64
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from urllib.parse import urlencode

from app import create_app, rows_for, import_numbers, result_page, MAX_IMPORTED

class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.password = "a" * 24
        self.app = create_app(self.password, self.root)
        self.auth = "Basic " + base64.b64encode(("admin:"+self.password).encode()).decode()
    def tearDown(self):
        self.temp.cleanup()
    def call(self,path="/",auth=True,method="GET",fields=None,query=""):
        body = urlencode(fields or {}).encode()
        env = {"PATH_INFO":path,"QUERY_STRING":query,"REQUEST_METHOD":method,"CONTENT_LENGTH":str(len(body)),"wsgi.input":io.BytesIO(body)}
        if auth:
            env["HTTP_AUTHORIZATION"] = self.auth
        result = {}
        def start(status,headers):
            result.update(status=status,headers=dict(headers))
        result["body"] = b"".join(self.app(env,start)).decode()
        return result
    def write(self,path,data):
        (self.root/path).write_text(json.dumps(data))
    def test_access(self):
        self.assertEqual(self.call(auth=False)["status"],"401 Unauthorized")
        self.assertEqual(self.call("/qr",auth=False)["status"],"401 Unauthorized")
        self.assertEqual(self.call("/health",auth=False)["status"],"200 OK")
        self.assertEqual(self.call()["headers"]["Cache-Control"],"no-store")
    def test_fail_closed_password(self):
        with self.assertRaises(RuntimeError):
            create_app("abc",self.root)
    def test_four_character_admin_password(self):
        self.app = create_app("a7X9",self.root)
        self.auth = "Basic " + base64.b64encode(b"admin:a7X9").decode()
        self.assertEqual(self.call()["status"],"200 OK")
        self.auth = "Basic " + base64.b64encode(b"other:a7X9").decode()
        self.assertEqual(self.call()["status"],"401 Unauthorized")
    def test_failed_login_cooldown(self):
        self.auth = "Basic " + base64.b64encode(b"admin:wrong").decode()
        for _ in range(5):
            self.assertEqual(self.call()["status"],"401 Unauthorized")
        self.assertEqual(self.call()["status"],"429 Too Many Requests")
    def test_selection_csrf_and_validation(self):
        self.write("state.json",{"connection":"Linked","chats":["test@g.us"]})
        token = re.search(r'name="csrf" value="([^"]+)"',self.call()["body"]).group(1)
        self.assertEqual(self.call("/select",method="POST",fields={"chat":"test@g.us"})["status"],"403 Forbidden")
        self.assertEqual(self.call("/select",method="POST",fields={"chat":"other@g.us","csrf":token})["status"],"400 Bad Request")
        self.assertEqual(self.call("/select",method="POST",fields={"chat":"test@g.us","csrf":token})["status"],"303 See Other")
        self.assertEqual(json.loads((self.root/"selection.json").read_text())["chat"],"test@g.us")
        self.assertEqual(self.call("/stop",method="POST",fields={"csrf":token})["status"],"303 See Other")
        self.assertEqual(json.loads((self.root/"selection.json").read_text()),{})
    def test_reconnect_requires_auth_csrf_and_stopped_bridge(self):
        self.write("state.json", {"connection":"Bridge stopped","bridge_detail":"Exit code 1"})
        page = self.call()["body"]
        self.assertIn("Reconnect WhatsApp",page)
        self.assertIn("Exit code 1",page)
        token = re.search(r'name="csrf" value="([^"]+)"',page).group(1)
        fields = {"csrf":token}
        self.assertEqual(self.call("/reconnect",auth=False,method="POST",fields=fields)["status"],"401 Unauthorized")
        self.assertEqual(self.call("/reconnect",method="POST")["status"],"400 Bad Request")
        self.assertEqual(self.call("/reconnect",method="POST",fields={"csrf":"bad"})["status"],"403 Forbidden")
        self.assertEqual(self.call("/reconnect",method="POST",fields=fields)["status"],"303 See Other")
        self.assertTrue((self.root/"restart-request.json").exists())
        for connection in ("Linked","Unlinked","Pairing","Reconnecting"):
            self.write("state.json",{"connection":connection})
            self.assertNotIn("Reconnect WhatsApp",self.call()["body"])
            self.assertEqual(self.call("/reconnect",method="POST",fields=fields)["status"],"409 Conflict")

    def test_automatic_own_chat_display(self):
        own = "111122223333@lid"
        self.write("state.json",{"connection":"Linked","chats":[own],"self_chat":own,"chat_names":{own:"My account (You)"},"selected":own,"selected_at":9})
        self.write("selection.json",{"chat":own,"enabled_at":9})
        page = self.call()["body"]
        self.assertIn("Active: My account (You)",page)
        self.assertIn("Message yourself",page)
        token = re.search(r'name="csrf" value="([^"]+)"',page).group(1)
        self.assertEqual(self.call("/stop",method="POST",fields={"csrf":token})["status"],"303 See Other")
        self.assertNotIn("Active: My account (You)",self.call()["body"])
    def test_conversation_names_and_rename(self):
        internal_id = "12345678901234@lid"
        self.write("state.json",{"connection":"Linked","chats":[internal_id,"123@g.us"],"chat_names":{internal_id:"Alice & Bob"}})
        self.write("selection.json",{"chat":internal_id,"enabled_at":3})
        page=self.call()["body"]
        self.assertIn("Alice &amp; Bob",page)
        self.assertIn("Active: Alice &amp; Bob",page)
        self.assertIn("Group ending 123",page)
        self.assertNotIn("Active: "+internal_id,page)
        token = re.search(r'name="csrf" value="([^"]+)"',page).group(1)
        self.assertEqual(self.call("/rename",method="POST",fields={"chat":"other@lid","name":"Other","csrf":token})["status"],"400 Bad Request")
        self.assertEqual(self.call("/rename",method="POST",fields={"chat":internal_id,"name":"My contact","csrf":token})["status"],"303 See Other")
        self.assertIn("Active: My contact",self.call()["body"])
        self.assertEqual(json.loads((self.root/"selection.json").read_text())["chat"],internal_id)
        self.assertEqual(self.call("/rename",method="POST",fields={"chat":internal_id,"name":"","csrf":token})["status"],"303 See Other")
        self.assertIn("Active: Alice &amp; Bob",self.call()["body"])
    def test_filter_and_scope(self):
        self.write("selection.json",{"chat":"test@g.us","enabled_at":3})
        state={"connection":"Linked","selected":"test@g.us","selected_at":3,"entries":[{"number":"12025550100","status":"registered"},{"number":"12025550101","status":"unregistered"},{"number":"12025550102","status":"unknown"}]}
        self.write("state.json",state)
        page=self.call(query="filter=registered")["body"]
        self.assertIn("12025550100",page)
        self.assertNotIn("12025550101",page)
        self.assertNotIn("12025550102",page)
        self.assertEqual(rows_for(state,{"chat":"test@g.us","enabled_at":4}),[])
    def test_detected_numbers_are_not_registration_results(self):
        self.write("selection.json", {"chat":"test@g.us","enabled_at":3})
        self.write("state.json", {"connection":"Linked","selected":"test@g.us","selected_at":3,"entries":[
            {"number":"12025550100","status":"detected"},
            {"number":"12025550101","status":"registered"},
        ]})
        page = self.call(query="filter=detected")["body"]
        self.assertIn("12025550100",page)
        self.assertIn("Detected (not checked)",page)
        self.assertNotIn("12025550101",page)
        self.assertNotIn("12025550100",self.call(query="filter=registered")["body"])

    def test_import_numbers_normalizes_csv_and_txt(self):
        self.assertEqual(import_numbers("contacts.txt",b"+1 (202) 555-0100\n+12025550100\ninvalid\n+442079460000"),["12025550100","442079460000"])
        self.assertEqual(import_numbers("contacts.csv",b"name,phone_number\nAlice,+12025550100\nBob,+1-202-555-0100"),["12025550100"])
        self.assertEqual(import_numbers("single.csv",b"+12025550100\n+442079460000"),["12025550100","442079460000"])
        with self.assertRaises(ValueError):
            import_numbers("contacts.exe",b"+12025550100")
        with self.assertRaises(ValueError):
            import_numbers("contacts.csv",b"name,status\nAlice,registered")
        self.assertEqual(len(import_numbers("many.txt", "\n".join("+1202555%04d" % i for i in range(35)).encode())),35)

    def test_large_local_import_and_pagination(self):
        # Synthetic fixtures exercise local processing only; no requests are sent.
        fixture = ["+" + str(10000000+i) for i in range(MAX_IMPORTED)]
        payload = ("\n".join(fixture + fixture[:50])).encode()
        numbers = import_numbers("large.txt",payload)
        self.assertEqual(len(numbers),MAX_IMPORTED)
        csv_numbers = import_numbers("large.csv",("phone_number\n"+"\n".join(fixture + fixture[:50])).encode())
        self.assertEqual(csv_numbers,numbers)
        selection = {"chat":"self@lid","enabled_at":3}
        imports = {**selection,"numbers":dict.fromkeys(numbers,10)}
        state = {"connection":"Linked","selected":"self@lid","selected_at":3,"entries":[{"number":numbers[0],"status":"registered"}]}
        counts, rows, total, page, pages = result_page(state,selection,imports,"all",1)
        self.assertEqual((total,page,pages),(100000,1,1000))
        self.assertEqual(counts["registered"],1)
        self.assertEqual(counts["detected"],99999)
        self.assertEqual(len(rows),100)
        self.assertEqual(rows[0]["status"],"registered")
        self.write("selection.json",selection)
        self.write("state.json",state)
        self.write("imports.json",imports)
        page = self.call(query="filter=detected&page=1000")["body"]
        self.assertIn("of 99,999",page)
        self.assertIn("Page 1,000 of 1,000",page)
        self.assertNotIn('class="green">Registered</td>',page)
        self.assertLess(page.count("<tr>"),102)
        with self.assertRaises(ValueError):
            import_numbers("too-large.txt",payload+b"\n+999999999")

    def test_upload_dedup_and_match_existing_status(self):
        self.write("selection.json",{"chat":"self@lid","enabled_at":3})
        self.write("state.json",{"connection":"Linked","selected":"self@lid","selected_at":3,"entries":[{"number":"12025550100","status":"registered"}]})
        page = self.call("/upload")["body"]
        self.assertIn('type="file"',page)
        self.assertNotIn('http-equiv="refresh"',page)
        token = re.search(r'name="csrf" value="([^"]+)"',page).group(1)
        def upload(csrf=token, consent="yes", authenticated=True):
            boundary = "upload-boundary"
            parts = []
            for name,value in [("csrf",csrf),("consent",consent)]:
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n')
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="contacts.txt"\r\nContent-Type: text/plain\r\n\r\n+12025550100\n+1 (202) 555-0101\n+12025550101\r\n--{boundary}--\r\n')
            body = "".join(parts).encode()
            env = {"PATH_INFO":"/upload","REQUEST_METHOD":"POST","CONTENT_TYPE":"multipart/form-data; boundary="+boundary,"CONTENT_LENGTH":str(len(body)),"wsgi.input":io.BytesIO(body)}
            if authenticated:
                env["HTTP_AUTHORIZATION"] = self.auth
            result = {}
            def start(status, headers):
                result["status"] = status
            list(self.app(env,start))
            return result["status"]
        self.assertEqual(upload(authenticated=False),"401 Unauthorized")
        self.assertEqual(upload(csrf="wrong"),"403 Forbidden")
        self.assertEqual(upload(consent="no"),"400 Bad Request")
        self.assertEqual(upload(),"303 See Other")
        self.assertEqual(upload(),"303 See Other")
        stored = json.loads((self.root/"imports.json").read_text())
        self.assertEqual(len(stored["numbers"]),2)
        all_page = self.call()["body"]
        self.assertEqual(all_page.count("+12025550100"),1)
        self.assertEqual(all_page.count("+12025550101"),1)
        self.assertIn("12025550100",self.call(query="filter=registered")["body"])
        self.assertIn("12025550101",self.call(query="filter=detected")["body"])
        self.assertEqual(self.call("/clear-upload",method="POST",fields={"csrf":token})["status"],"303 See Other")
        self.assertNotIn("12025550101",self.call()["body"])
        self.assertIn("12025550100",self.call()["body"])

    def test_faster_refresh_only_while_dashboard_active(self):
        self.assertIn('src="/refresh.js"',self.call()["body"])
        self.assertIn("Refreshes every 4 seconds",self.call()["body"])
        self.assertIn('href="/?filter=registered&amp;page=1">Refresh now',self.call(query="filter=registered")["body"])
        script = self.call("/refresh.js")
        self.assertEqual(script["status"],"200 OK")
        self.assertIn("4000",script["body"])
        self.assertIn('visibilityState !== "visible"',script["body"])
        self.assertIn("edited",script["body"])
        self.assertIn("script-src 'self'",self.call()["headers"]["Content-Security-Policy"])
        self.assertEqual(self.call("/refresh.js",auth=False)["status"],"401 Unauthorized")

    def test_escapes_and_no_lookup_route(self):
        self.write("state.json",{"connection":"<script>alert(1)</script>","chats":[]})
        self.assertNotIn("<script>",self.call()["body"])
        self.assertEqual(self.call("/lookup",method="POST")["status"],"404 Not Found")

if __name__ == "__main__":
    unittest.main()
