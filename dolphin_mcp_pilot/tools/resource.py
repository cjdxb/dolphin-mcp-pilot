#!/usr/bin/env python3
# Copyright 2026 iFLYTEK CO., LTD.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Resource file and folder management tools (DS 3.3+ API, path based).

DS 3.3 dropped numeric resource ids and the UDF type: every resource is addressed
by its fullName, an absolute storage path such as
"/dolphinscheduler/default/resources/scripts/etl.py". Tools also accept a path
relative to the current tenant's resource root, e.g. "scripts/etl.py".
"""

import base64
import os
import urllib.parse

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import config
from ..client import (
    ds_get,
    ds_post,
    ds_put,
    ds_delete,
    ds_post_multipart,
    ds_download_bytes,
    guess_content_type,
)
from ..utils import require_ok


def _reject_server_path_over_http(param: str, alternative: str) -> None:
    """Keep remote callers away from the server's own file system."""
    if config.DS_MCP_TRANSPORT == "http":
        raise ToolError(f"{param} is only available in stdio mode; {alternative}")


def _full_path(name: str) -> str:
    """Return the absolute storage path for a relative path or a fullName."""
    result = ds_get("/resources/base-dir?type=FILE")
    require_ok(result, "get resource base dir")
    base = result["data"].rstrip("/")  # <storage root>/<tenant>/resources
    root = base.rsplit("/", 2)[0] or base
    path = (name or "").rstrip("/")
    if path.startswith(f"{root}/"):
        return path
    relative = path.strip("/")
    return f"{base}/{relative}" if relative else base


def _list_tree() -> list:
    """Return the resource tree of the current tenant."""
    result = ds_get("/resources/list?type=FILE")
    require_ok(result, "list resources")
    return result.get("data") or []


def _get_resource_by_name(name: str) -> dict:
    """Find a resource in the current tenant's tree by path."""
    target = _full_path(name)
    pending = _list_tree()
    while pending:
        item = pending.pop()
        if (item.get("fullName") or "").rstrip("/") == target:
            return item
        pending.extend(item.get("children") or [])
    raise ValueError(f"Resource '{name}' not found (looked for {target})")


def normalize_resource_list(resource_list: list) -> list:
    """Normalize to the DS 3.3+ format: [{"resourceName": fullName}].

    Accepts paths (relative or fullName) and dicts that already carry
    resourceName. Raises ValueError if a path cannot be found.
    """
    normalized = []
    for item in resource_list or []:
        if isinstance(item, str):
            normalized.append({"resourceName": _get_resource_by_name(item)["fullName"]})
        elif isinstance(item, dict) and item.get("resourceName"):
            normalized.append({"resourceName": item["resourceName"]})
        else:
            raise ValueError(
                f"Unsupported resource reference {item!r}: DS 3.3+ has no numeric "
                "resource ids, use a path such as 'scripts/etl.py'"
            )
    return normalized


def register_resource_tools(mcp: MCPServer):
    """Register resource file management MCP tools."""

    # ================================================================
    # Read operations
    # ================================================================

    @mcp.tool()
    def ds_list_resources(full_name: str = "") -> list:
        """List resources (files and folders) of the current tenant as a tree.

        Args:
            full_name: Folder to list (its children are returned) or a single file;
                       relative path or fullName. Empty = everything from the root
        """
        if not full_name.strip("/"):
            return _list_tree()
        node = _get_resource_by_name(full_name)
        # "dirctory" is the actual spelling in the DS response
        return (node.get("children") or []) if node.get("dirctory") else [node]

    @mcp.tool()
    def ds_view_resource(
        full_name: str, skip_line_num: int = 0, limit: int = 1000
    ) -> dict:
        """View resource file content (paginated, text files only).

        Args:
            full_name: Relative path (e.g. "scripts/etl.py") or fullName
            skip_line_num: Number of lines to skip
            limit: Max lines to read
        """
        query = urllib.parse.urlencode(
            {
                "fullName": _full_path(full_name),
                "skipLineNum": skip_line_num,
                "limit": limit,
            }
        )
        result = ds_get(f"/resources/view?{query}")
        require_ok(result, "view resource content")
        return result.get("data", {})

    @mcp.tool()
    def ds_get_resource_by_name(full_name: str) -> dict:
        """Find a resource (file or folder) by path, returning its metadata.

        Args:
            full_name: Relative path, e.g. "public/test.py" or "scripts", or fullName
        """
        return _get_resource_by_name(full_name)

    @mcp.tool()
    def ds_download_resource(full_name: str, save_to: str = "") -> dict:
        """Download a resource file (supports binary, e.g. jar, zip).

        Args:
            full_name: Relative path or fullName
            save_to: Optional local save path, stdio mode only (rejected over HTTP).
                     If empty, returns base64-encoded content.

        Returns:
            If save_to provided: {"full_name", "saved_to", "size"}
            Otherwise: {"full_name", "size", "content_base64"}
        """
        if save_to:
            _reject_server_path_over_http(
                "save_to", "omit it to get the content as base64"
            )
        path = _full_path(full_name)
        query = urllib.parse.urlencode({"fullName": path})
        content = ds_download_bytes(f"/resources/download?{query}")
        size = len(content)

        if save_to:
            parent = os.path.dirname(os.path.abspath(save_to))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(save_to, "wb") as f:
                f.write(content)
            return {
                "full_name": path,
                "saved_to": os.path.abspath(save_to),
                "size": size,
            }

        return {
            "full_name": path,
            "size": size,
            "content_base64": base64.b64encode(content).decode("ascii"),
        }

    # ================================================================
    # Write operations
    # ================================================================

    @mcp.tool()
    def ds_create_folder(name: str, current_dir: str = "/") -> dict:
        """Create a folder in the resource area.

        Args:
            name: Folder name (no path prefix, e.g. "scripts")
            current_dir: Parent directory (relative path or fullName), default root "/"
        """
        parent = _full_path(current_dir)
        result = ds_post(
            "/resources/directory",
            data={"type": "FILE", "name": name, "currentDir": parent},
        )
        require_ok(result, "create resource folder")
        return {
            "name": name,
            "current_dir": parent,
            "full_name": f"{parent}/{name}",
            "status": "created",
        }

    @mcp.tool()
    def ds_online_create_file(
        file_name: str,
        suffix: str,
        content: str,
        current_dir: str = "/",
    ) -> dict:
        """Create a text file inline (no upload required).

        Args:
            file_name: Filename without extension (e.g. "my_script")
            suffix: File extension without dot (e.g. "py" / "sh" / "sql")
            content: Text content to write
            current_dir: Parent directory (relative path or fullName), default root "/"
        """
        parent = _full_path(current_dir)
        result = ds_post(
            "/resources/online-create",
            data={
                "type": "FILE",
                "fileName": file_name,
                "suffix": suffix,
                "content": content,
                "currentDir": parent,
            },
        )
        require_ok(result, "create file online")
        return {
            "file_name": f"{file_name}.{suffix}",
            "current_dir": parent,
            "full_name": f"{parent}/{file_name}.{suffix}",
            "status": "created",
        }

    @mcp.tool()
    def ds_upload_file(
        local_path: str = "",
        file_name: str = "",
        file_content_base64: str = "",
        current_dir: str = "/",
    ) -> dict:
        """Upload a file to the resource area (supports binary, e.g. jar / zip).

        Two ways to provide file content:
            Method 1: local_path — path on the MCP server machine, stdio mode only
                      (rejected over HTTP)
            Method 2: file_name + file_content_base64 — base64-encoded content

        Args:
            local_path: Local file path (Method 1)
            file_name: Filename with extension (Method 2)
            file_content_base64: Base64-encoded file content (Method 2)
            current_dir: Parent directory (relative path or fullName), default root "/"
        """
        if local_path:
            _reject_server_path_over_http(
                "local_path", "send file_name and file_content_base64"
            )
            if not os.path.isfile(local_path):
                raise ValueError(f"Local file not found: {local_path}")
            with open(local_path, "rb") as f:
                content_bytes = f.read()
            fname = file_name or os.path.basename(local_path)
        elif file_name and file_content_base64:
            content_bytes = base64.b64decode(file_content_base64)
            fname = file_name
        else:
            raise ValueError(
                "Must provide local_path or both file_name + file_content_base64"
            )

        parent = _full_path(current_dir)
        result = ds_post_multipart(
            "/resources",
            fields={"type": "FILE", "name": fname, "currentDir": parent},
            files={"file": (fname, content_bytes, guess_content_type(fname))},
        )
        require_ok(result, "upload file")
        return {
            "file_name": fname,
            "current_dir": parent,
            "full_name": f"{parent}/{fname}",
            "size": len(content_bytes),
            "status": "uploaded",
        }

    @mcp.tool()
    def ds_update_resource_content(full_name: str, content: str) -> dict:
        """Update resource file content (text files only).

        ⚠️ Changes take effect immediately. Workflows referencing this script
        will use the new version on their next execution.

        Args:
            full_name: Relative path or fullName
            content: New file content
        """
        path = _full_path(full_name)
        result = ds_put(
            "/resources/update-content",
            data={"fullName": path, "content": content},
        )
        require_ok(result, "update resource content")
        return {"full_name": path, "status": "updated"}

    @mcp.tool()
    def ds_rename_resource(full_name: str, new_name: str) -> dict:
        """Rename a resource file or folder.

        ⚠️ Warning: tasks reference resources by path, so workflow tasks that use
        this resource (or anything inside this folder) break until updated.

        Args:
            full_name: Relative path or fullName
            new_name: New name (filename or folder name only, no path prefix)
        """
        path = _full_path(full_name)
        result = ds_put("/resources", data={"fullName": path, "name": new_name})
        require_ok(result, "rename resource")
        return {
            "full_name": path,
            "new_name": new_name,
            "status": "renamed",
            "warning": (
                "The resource path changed. "
                "Update workflow tasks that reference the old path."
            ),
        }

    @mcp.tool()
    def ds_delete_resource(full_name: str, recursive: bool = False) -> dict:
        """Delete a resource (file or folder).

        ⚠️ Warning: Deletion is irreversible. Resources referenced by workflow
        tasks will cause those tasks to fail on next execution.

        DS itself always deletes folders recursively, so this tool refuses a
        non-empty folder unless recursive=True.

        Args:
            full_name: Relative path or fullName
            recursive: Allow deleting a non-empty folder (default False)

        Returns:
            {"full_name", "status", "deleted_children"}
        """
        node = _get_resource_by_name(full_name)
        path = node["fullName"]

        children = []
        pending = list(node.get("children") or [])
        while pending:
            child = pending.pop()
            children.append(child.get("fullName"))
            pending.extend(child.get("children") or [])
        if children and not recursive:
            raise ValueError(
                f"Folder '{path}' is not empty ({len(children)} items); "
                "pass recursive=True to delete it with its contents"
            )

        query = urllib.parse.urlencode({"fullName": path})
        result = ds_delete(f"/resources?{query}")
        require_ok(result, "delete resource")
        return {"full_name": path, "status": "deleted", "deleted_children": children}
