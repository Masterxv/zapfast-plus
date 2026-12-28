import base64
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from urllib.parse import urlencode

from app import create_app, rows_for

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
            create_app("abc",self.root,access_key="")
        with self.assertRaises(RuntimeError):
            create_app("1234",self.root,access_key="")
    def test_short_password_with_access_key(self):
        key = "random-key_" + "x" * 24
        self.app = create_app("1234",self.root,access_key=key)
        self.auth = "Basic " + base64.b64encode((key+":1234").encode()).decode()
        self.assertEqual(self.call()["status"],"200 OK")
        self.auth = "Basic " + base64.b64encode(b"admin:1234").decode()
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
    def test_filter_and_scope(self):
        self.write("selection.json",{"chat":"test@g.us","enabled_at":3})
        state={"connection":"Linked","selected":"test@g.us","selected_at":3,"entries":[{"number":"12025550100","status":"registered"},{"number":"12025550101","status":"unregistered"},{"number":"12025550102","status":"unknown"}]}
        self.write("state.json",state)
        page=self.call(query="filter=registered")["body"]
        self.assertIn("12025550100",page)
        self.assertNotIn("12025550101",page)
        self.assertNotIn("12025550102",page)
        self.assertEqual(rows_for(state,{"chat":"test@g.us","enabled_at":4}),[])
    def test_escapes_and_no_lookup_route(self):
        self.write("state.json",{"connection":"<script>alert(1)</script>","chats":[]})
        self.assertNotIn("<script>",self.call()["body"])
        self.assertEqual(self.call("/lookup",method="POST")["status"],"404 Not Found")

if __name__ == "__main__":
    unittest.main()
