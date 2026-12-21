"""Check every request the tools send against the DolphinScheduler 3.4.3 REST API.

ds_3_4_3_contract.json was extracted from the 3.4.3 controller sources:
"METHOD /path" -> [required params, optional params]. No DS instance is needed.
"""

import asyncio
import copy
import json
import re
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from dolphin_mcp_pilot import auth, client, config, mcp
from dolphin_mcp_pilot.tools import project, resource

CONTRACT = json.loads(
    (Path(__file__).parent / "ds_3_4_3_contract.json").read_text(encoding="utf-8")
)
# Literal paths win over templates, as in Spring
ROUTES = sorted(CONTRACT, key=lambda route: route.count("{"))

BASE = "/data/ds/default/resources"
WF = 100
GLOBAL_PARAMS = '[{"prop":"env","direct":"IN","type":"VARCHAR","value":"prod"}]'
SCHEDULE = {
    "id": 8,
    "workflowDefinitionCode": WF,
    "crontab": "0 0 6 * * ? *",
    "releaseState": "ONLINE",
    "startTime": "2026-01-01 00:00:00",
    "endTime": "2030-01-01 00:00:00",
    "timezoneId": "UTC",
    "missedFirePolicy": "SKIP_MISSED",
    "warningType": "FAILURE",
    "warningGroupId": 3,
    "failureStrategy": "CONTINUE",
    "workerGroup": "etl",
    "tenantCode": "dstest",
    "environmentCode": 55,
    "workflowInstancePriority": "HIGH",
}
TREE = [
    {
        "name": "scripts",
        "fullName": f"{BASE}/scripts",
        "dirctory": True,
        "children": [
            {"name": "a.py", "fullName": f"{BASE}/scripts/a.py", "children": []}
        ],
    }
]


class FakeDS:
    """Validates each call against the contract and returns 3.4.3-shaped data."""

    def __init__(self):
        self.calls = []

    def _check(self, method, path, params):
        for route in ROUTES:
            route_method, template = route.split(" ")
            pattern = re.sub(r"\{\w+\}", "[^/]+", template)
            if route_method == method and re.fullmatch(pattern, path):
                break
        else:
            raise AssertionError(f"DS 3.4.3 has no endpoint {method} {path}")
        required, optional = CONTRACT[route]
        missing = set(required) - set(params)
        unknown = set(params) - set(required) - set(optional)
        assert not missing, f"{route}: missing {missing}"
        assert not unknown, f"{route}: DS ignores {unknown}"
        self.calls.append((method, path, params))
        return route

    def request(self, method, path, data=None, json_body=None, timeout=None):
        parts = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(parts.query))
        route = self._check(method, parts.path, {**query, **(data or {})})
        return {
            "code": 0,
            "msg": "success",
            "data": copy.deepcopy(self._data(route, query)),
        }

    def multipart(self, method, path, fields=None, files=None):
        self._check(method, path, {**(fields or {}), **(files or {})})
        return {"code": 0, "data": None}

    def download(self, path):
        self.request("GET", path)
        return b"x"

    def _data(self, route, query):
        definition = "/projects/{projectCode}/workflow-definition"
        instances = "/projects/{projectCode}/workflow-instances"
        workflow = {"code": WF, "name": "wf", "version": 2, "releaseState": "ONLINE"}
        workflow |= {"globalParams": GLOBAL_PARAMS, "locations": "[]", "timeout": 0}
        proj = {"id": 1, "code": 1, "name": "p", "description": ""}
        return {
            "GET /projects": {"totalList": [proj]},
            "GET /projects/created-and-authed": [proj],
            "POST /projects": proj,
            f"GET {definition}": {"totalList": [workflow]},
            f"GET {definition}/simple-list": [workflow],
            f"POST {definition}": workflow,
            f"GET {definition}/{{code}}/versions": {"totalList": [workflow]},
            f"GET {definition}/{{code}}": {
                "workflowDefinition": workflow,
                "workflowTaskRelationList": [
                    {"preTaskCode": 0, "postTaskCode": 501},
                    {"preTaskCode": 501, "postTaskCode": 502},
                ],
                "taskDefinitionList": [
                    {
                        "code": 501,
                        "name": "t1",
                        "taskType": "SQL",
                        "taskParams": {"sql": "SELECT 1", "datasource": 1},
                    },
                    {
                        "code": 502,
                        "name": "t2",
                        "taskType": "SHELL",
                        "taskParams": {"rawScript": "echo"},
                    },
                ],
            },
            "GET /projects/{projectCode}/task-definition/gen-task-codes": [
                900 + i for i in range(int(query.get("genNum", 0)))
            ],
            f"GET {instances}": {
                "totalList": [
                    {"id": 20, "workflowDefinitionCode": WF, "state": "FAILURE"}
                ]
            },
            f"GET {instances}/{{id}}/tasks": {
                "workflowInstanceState": "FAILURE",
                "taskList": [{"id": 30, "name": "t1", "state": "FAILURE"}],
            },
            "GET /projects/{projectCode}/schedules": {"totalList": [SCHEDULE]},
            "POST /projects/{projectCode}/schedules": SCHEDULE,
            "GET /datasources/list": [{"id": 1, "name": "doris", "type": "MYSQL"}],
            "GET /log/detail": {"lineNum": 1, "message": "ERROR boom"},
            "GET /resources/base-dir": BASE,
            "GET /resources/list": TREE,
        }.get(route)


P = {"project_name": "p"}
W = {**P, "workflow_code": WF}
INSTANCE = {**P, "process_instance_id": 20}
SCHED = {**P, "schedule_id": 8}
FILE = {"full_name": "scripts/a.py"}
DAG_TASKS = [
    {"name": "sh", "type": "SHELL", "script": "ls", "resource_list": ["scripts/a.py"]},
    {"name": "sub", "type": "SUB_PROCESS", "sub_process_code": 7},
    {
        "name": "dep",
        "type": "DEPENDENT",
        "depend_items": [{"project_code": 1, "definition_code": 2}],
    },
]
TOOL_CALLS = [
    ("ds_test_connection", {}),
    ("ds_list_projects", {}),
    ("ds_create_project", {"name": "p2"}),
    ("ds_rename_project", {"old_name": "p", "new_name": "p2"}),
    ("ds_delete_project", P),
    ("ds_list_datasources", {}),
    ("ds_list_users", {}),
    ("ds_list_tenants", {}),
    ("ds_monitor_masters", {}),
    ("ds_monitor_workers", {}),
    ("ds_list_workflows", P),
    ("ds_list_workflows", {**P, "use_simple": True}),
    ("ds_get_workflow", {**W, "compact": True}),
    (
        "ds_create_workflow",
        {**P, "name": "n", "sql_statements": "SELECT 1", "datasource_id": 1},
    ),
    ("ds_release_workflow", W),
    ("ds_run_workflow", {**W, "start_task_names": ["t1"]}),
    ("ds_delete_workflow", W),
    (
        "ds_update_workflow",
        {**W, "task_definitions": [{"code": 501}], "task_relations": []},
    ),
    ("ds_get_task_detail", {**W, "task_name": "t1"}),
    ("ds_list_workflow_versions", W),
    ("ds_rollback_workflow_version", {**W, "version": 1}),
    ("ds_clone_workflow", {**P, "source_workflow_code": WF, "new_name": "n"}),
    (
        "ds_create_dag_workflow",
        {**P, "name": "n", "tasks": DAG_TASKS, "relations": [], "schedule": True},
    ),
    (
        "ds_modify_workflow_dag",
        {**W, "operations": [{"action": "delete_task", "task_name": "t2"}]},
    ),
    (
        "ds_patch_task_content",
        {**W, "task_name": "t1", "old_str": "1", "new_str": "2"},
    ),
    ("ds_update_task_param", {**W, "task_name": "t1", "updates": {"sql": "SELECT 2"}}),
    ("ds_list_process_instances", {**W, "state": "FAILURE"}),
    ("ds_stop_process_instance", INSTANCE),
    ("ds_pause_process_instance", INSTANCE),
    ("ds_resume_process_instance", INSTANCE),
    ("ds_rerun_process_instance", INSTANCE),
    ("ds_rerun_from_failure", INSTANCE),
    ("ds_delete_process_instance", INSTANCE),
    ("ds_complement_data", {**W, "partition_date": "2026-01-01"}),
    ("ds_list_task_instances", INSTANCE),
    ("ds_get_task_log", {"task_instance_id": 30}),
    ("ds_force_task_success", {**P, "task_instance_id": 30}),
    ("ds_get_latest_failure_log", W),
    ("ds_list_schedules", W),
    ("ds_set_schedule", {**W, "cron": "0 0 6 * * ? *"}),
    ("ds_online_schedule", SCHED),
    ("ds_offline_schedule", SCHED),
    ("ds_delete_schedule", SCHED),
    ("ds_update_schedule_cron", {**SCHED, "cron": "0 0 7 * * ? *"}),
    ("ds_list_resources", {"full_name": "scripts"}),
    ("ds_view_resource", FILE),
    ("ds_get_resource_by_name", FILE),
    ("ds_download_resource", FILE),
    ("ds_create_folder", {"name": "d"}),
    ("ds_online_create_file", {"file_name": "b", "suffix": "py", "content": "x"}),
    ("ds_upload_file", {"file_name": "b.jar", "file_content_base64": "eA=="}),
    ("ds_update_resource_content", {**FILE, "content": "x"}),
    ("ds_rename_resource", {**FILE, "new_name": "b.py"}),
    ("ds_delete_resource", FILE),
]
# Tools without a fixed endpoint of their own
NO_ENDPOINT = {"ds_help", "ds_skip_task"} | {
    f"ds_raw_{method}" for method in ("get", "post", "put", "delete")
}


class DsApiContractTests(unittest.TestCase):
    def setUp(self):
        self.ds = FakeDS()
        for target, name, fake in (
            (client, "ds_api_request", self.ds.request),
            (project, "ds_api_request", self.ds.request),
            (client, "_multipart_request", self.ds.multipart),
            (resource, "ds_download_bytes", self.ds.download),
            (project, "get_current_token", lambda: "token"),
        ):
            patcher = patch.object(target, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

        url = patch.object(config, "DS_API_BASE", "http://ds/dolphinscheduler")
        url.start()
        self.addCleanup(url.stop)

    def call(self, name, args):
        tool = mcp._tool_manager.get_tool(name)
        return tool.fn(**args)

    def last(self, method, suffix):
        return next(
            params
            for m, path, params in reversed(self.ds.calls)
            if m == method and path.endswith(suffix)
        )

    def test_every_tool_is_covered(self):
        names = {tool.name for tool in asyncio.run(mcp.list_tools())}
        self.assertEqual(names, {name for name, _ in TOOL_CALLS} | NO_ENDPOINT)

    def test_requests_match_contract(self):
        for name, args in TOOL_CALLS:
            with self.subTest(tool=name):
                self.ds.calls.clear()
                result = self.call(name, args)
                self.assertTrue(self.ds.calls)
                if isinstance(result, dict):
                    self.assertNotIn("errors", result)

    def test_workflow_edits_keep_global_params(self):
        for name in ("ds_update_workflow", "ds_modify_workflow_dag"):
            with self.subTest(tool=name):
                self.call(name, dict(TOOL_CALLS)[name])
                sent = self.last("PUT", f"/workflow-definition/{WF}")
                self.assertEqual(sent["globalParams"], GLOBAL_PARAMS)

    def test_cron_update_keeps_other_schedule_settings(self):
        self.call("ds_update_schedule_cron", {**SCHED, "cron": "0 0 7 * * ? *"})
        sent = self.last("PUT", "/schedules/8")
        param = json.loads(sent.pop("schedule"))
        self.assertEqual(sent, {key: SCHEDULE[key] for key in sent})
        self.assertEqual(sent["tenantCode"], "dstest")
        self.assertEqual(param["crontab"], "0 0 7 * * ? *")
        self.assertEqual(param["timezoneId"], "UTC")
        self.assertEqual(param["missedFirePolicy"], "SKIP_MISSED")

    def test_run_workflow_sends_task_codes(self):
        self.call("ds_run_workflow", {**W, "start_task_names": ["t2"]})
        sent = self.last("POST", "/executors/start-workflow-instance")
        self.assertEqual(sent["startNodeList"], "502")

    def test_complement_sends_json_dates_and_parallelism(self):
        for mode in ("RUN_MODE_SERIAL", "RUN_MODE_PARALLEL"):
            args = {"start_date": "2026-01-01", "end_date": "2026-01-02"}
            self.call("ds_complement_data", {**W, **args, "run_mode": mode})
            sent = self.last("POST", "/executors/start-workflow-instance")
            self.assertEqual(
                json.loads(sent["scheduleTime"]),
                {
                    "complementScheduleDateList": "2026-01-01 00:00:00,2026-01-02 00:00:00"
                },
            )
            self.assertEqual(sent["expectedParallelismNumber"], 2)

    def test_dag_uses_renamed_task_types_and_resource_paths(self):
        self.call("ds_create_dag_workflow", dict(TOOL_CALLS)["ds_create_dag_workflow"])
        sent = self.last("POST", "/workflow-definition")
        shell, sub, dep = json.loads(sent["taskDefinitionJson"])
        self.assertEqual(
            shell["taskParams"]["resourceList"],
            [{"resourceName": f"{BASE}/scripts/a.py"}],
        )
        self.assertEqual(sub["taskType"], "SUB_WORKFLOW")
        self.assertEqual(sub["taskParams"]["workflowDefinitionCode"], 7)
        item = dep["taskParams"]["dependence"]["dependTaskList"][0]["dependItemList"][0]
        self.assertEqual(item["dependentType"], "DEPENDENT_ON_WORKFLOW")

    def test_monitor_uses_node_type_enum(self):
        self.call("ds_monitor_masters", {})
        self.call("ds_monitor_workers", {})
        paths = [path for _, path, _ in self.ds.calls]
        self.assertEqual(paths, ["/monitor/MASTER", "/monitor/WORKER"])

    def test_resource_paths(self):
        for name in ("scripts/a.py", "/scripts/a.py", f"{BASE}/scripts/a.py"):
            self.assertEqual(resource._full_path(name), f"{BASE}/scripts/a.py")
        for name in ("", "/", BASE):
            self.assertEqual(resource._full_path(name), BASE)
        other_tenant = "/data/ds/other/resources/x.py"
        self.assertEqual(resource._full_path(other_tenant), other_tenant)
        with self.assertRaisesRegex(ValueError, "numeric"):
            resource.normalize_resource_list([67])

    def test_delete_refuses_non_empty_folder(self):
        with self.assertRaisesRegex(ValueError, "not empty"):
            self.call("ds_delete_resource", {"full_name": "scripts"})
        self.assertNotIn("DELETE", [method for method, _, _ in self.ds.calls])
        result = self.call(
            "ds_delete_resource", {"full_name": "scripts", "recursive": True}
        )
        self.assertEqual(result["deleted_children"], [f"{BASE}/scripts/a.py"])

    def test_server_paths_are_stdio_only(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder, "in.txt"), Path(folder, "sub", "out.txt")
            source.write_text("secret")
            upload = ("ds_upload_file", {"local_path": str(source)})
            download = ("ds_download_resource", {**FILE, "save_to": str(target)})

            with patch.object(config, "DS_MCP_TRANSPORT", "http"):
                for name, args in (upload, download):
                    with self.assertRaisesRegex(ToolError, "stdio"):
                        self.call(name, args)
                # base64 transfer keeps working
                self.call("ds_download_resource", FILE)
                self.call(*next(c for c in TOOL_CALLS if c[0] == "ds_upload_file"))
                self.assertFalse(target.parent.exists())

            with patch.object(config, "DS_MCP_TRANSPORT", "stdio"):
                self.assertEqual(self.call(*upload)["size"], len("secret"))
                self.call(*download)
                self.assertEqual(target.read_bytes(), b"x")


class SessionCacheTests(unittest.TestCase):
    def test_cached_session_requires_the_same_password(self):
        auth.clear_cache()
        self.addCleanup(auth.clear_cache)
        logins = []

        class Response:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return json.dumps(self.body).encode()

        class Opener:
            def open(self, req, timeout):
                form = urllib.parse.parse_qs(req.data.decode())
                logins.append(form["userPassword"][0])
                if logins[-1] != "right":
                    return Response({"code": 10013, "msg": "bad password"})
                return Response({"code": 0, "data": {"sessionId": "sid"}})

        def login_as(password):
            with auth.request_credentials(user="admin", password=password):
                return auth.login()

        with (
            patch.object(auth.urllib.request, "build_opener", return_value=Opener()),
            patch.object(auth, "get_ds_url", return_value="http://ds"),
        ):
            self.assertEqual(login_as("right"), "sid")
            with self.assertRaisesRegex(RuntimeError, "login failed"):
                login_as("wrong")
            self.assertEqual(login_as("right"), "sid")
        # The second correct login is served from the cache
        self.assertEqual(logins, ["right", "wrong"])


if __name__ == "__main__":
    unittest.main()
