"""Atlan access layer.

Resolves a Context Studio repository (the GUID in the
``/context-studio/<guid>`` URL) to its output Skill and the Skill's artifacts,
and downloads artifact contents.

Two transports are used deliberately:

* **httpx** for entity reads against the public metastore REST API
  (``/api/meta/entity/guid/<guid>``). Simple, no SDK coupling.
* **pyatlan** (the official Atlan SDK) for presigned object-store URLs. The
  presigned-URL route lives behind a different internal service and the SDK
  handles cloud-provider differences (S3 / Azure Blob / GCS) for us.

Note: Atlan tenants sit behind Cloudflare, which rejects non-browser
User-Agents with HTTP 1010. We therefore send a browser UA on every call.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import httpx

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)


@dataclasses.dataclass
class Artifact:
    """A single SkillArtifact attached to a repo's output Skill."""

    guid: str
    display_name: str          # e.g. "skills/account-analysis/SKILL.md" or "cortex/model.yaml"
    file_type: str             # "yaml" | "json" | "md" | ...
    file_path: str             # "s3://atlan-bucket/context-repos/<repo>/<rel_path>"
    object_key: str            # storage key relative to the bucket (what presigned wants)
    description: str = ""

    @property
    def relative_path(self) -> str:
        """Path of the artifact within the repo folder (display_name is canonical)."""
        return self.display_name


@dataclasses.dataclass
class Repo:
    """A Context Studio repository and its resolved output Skill."""

    guid: str
    name: str
    qualified_name: str
    description: str
    output_skill_guid: str
    artifacts: list[Artifact]

    @property
    def slug(self) -> str:
        """Filesystem/Snowflake-safe identifier derived from the repo name."""
        import re

        s = re.sub(r"[^0-9a-zA-Z]+", "_", self.name.strip().lower()).strip("_")
        return s or self.guid.replace("-", "")[:16]


class AtlanError(RuntimeError):
    pass


class AtlanClient:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 90.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._http = httpx.Client(
            timeout=timeout,
            headers={
                "authorization": f"Bearer {api_key}",
                "accept": "application/json",
                "user-agent": _BROWSER_UA,
            },
            follow_redirects=True,
        )
        # Lazily created pyatlan client (only needed for downloads).
        self._pyatlan = None

    # ---- entity reads (httpx) -------------------------------------------------

    def _entity(self, guid: str) -> dict[str, Any]:
        url = f"{self.base_url}/api/meta/entity/guid/{guid}?ignoreRelationships=false"
        r = self._http.get(url)
        if r.status_code != 200:
            raise AtlanError(
                f"GET entity {guid} -> HTTP {r.status_code}: {r.text[:300]}"
            )
        return r.json().get("entity", {})

    def resolve_repo(self, repo_guid: str) -> Repo:
        """Resolve a Context Studio repo GUID to a fully-populated ``Repo``."""
        ent = self._entity(repo_guid)
        type_name = ent.get("typeName")
        if type_name != "ContextRepository":
            raise AtlanError(
                f"{repo_guid} is a {type_name!r}, not a ContextRepository. "
                "Use the GUID from the /context-studio/<guid> URL."
            )
        attrs = ent.get("attributes", {})
        rels = ent.get("relationshipAttributes", {})
        skill_ref = rels.get("contextOutputSkill")
        if not skill_ref or not skill_ref.get("guid"):
            raise AtlanError(
                f"Repo {repo_guid} ({attrs.get('name')}) has no contextOutputSkill. "
                "Has the repo finished building?"
            )
        skill_guid = skill_ref["guid"]
        artifacts = self._list_artifacts(skill_guid)
        return Repo(
            guid=repo_guid,
            name=attrs.get("name") or repo_guid,
            qualified_name=attrs.get("qualifiedName") or "",
            description=attrs.get("description") or attrs.get("userDescription") or "",
            output_skill_guid=skill_guid,
            artifacts=artifacts,
        )

    def _list_artifacts(self, skill_guid: str) -> list[Artifact]:
        skill = self._entity(skill_guid)
        refs = skill.get("relationshipAttributes", {}).get("skillArtifacts", []) or []
        out: list[Artifact] = []
        for ref in refs:
            aguid = ref.get("guid")
            if not aguid:
                continue
            a = self._entity(aguid).get("attributes", {})
            file_path = a.get("filePath") or ""
            out.append(
                Artifact(
                    guid=aguid,
                    display_name=a.get("displayName") or a.get("name") or aguid,
                    file_type=(a.get("fileType") or "").lower(),
                    file_path=file_path,
                    object_key=_object_key_from_file_path(file_path),
                    description=a.get("description") or "",
                )
            )
        return out

    # ---- downloads (pyatlan presigned) ---------------------------------------

    def _ensure_pyatlan(self):
        if self._pyatlan is None:
            from pyatlan.client.atlan import AtlanClient as _PyAtlan

            self._pyatlan = _PyAtlan(base_url=self.base_url, api_key=self.api_key)
        return self._pyatlan

    def download(self, artifact: Artifact) -> str:
        """Return the text content of an artifact via a presigned GET URL."""
        from pyatlan.model.file import PresignedURLRequest

        client = self._ensure_pyatlan()
        if not artifact.object_key:
            raise AtlanError(
                f"Artifact {artifact.display_name} has no resolvable object key "
                f"(filePath={artifact.file_path!r})."
            )
        url = client.files.generate_presigned_url(
            PresignedURLRequest(
                key=artifact.object_key,
                expiry="30m",
                method=PresignedURLRequest.Method.GET,
            )
        )
        if not url:
            raise AtlanError(f"Empty presigned URL for {artifact.display_name}")
        # IMPORTANT: the presigned URL carries its own query-string signature.
        # We must NOT send the Atlan Authorization header to the object store, or
        # it rejects the request ("Only one auth mechanism allowed"). Use a bare
        # request with just the browser UA.
        r = httpx.get(
            url,
            headers={"user-agent": _BROWSER_UA},
            follow_redirects=True,
            timeout=self._http.timeout,
        )
        if r.status_code != 200:
            raise AtlanError(
                f"Download {artifact.display_name} -> HTTP {r.status_code}: {r.text[:200]}"
            )
        return r.text

    def close(self):
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _object_key_from_file_path(file_path: str) -> str:
    """Strip the ``s3://<bucket>/`` (or azure/gcs) prefix to get the object key.

    Examples
    --------
    ``s3://atlan-bucket/context-repos/<guid>/cortex/model.yaml``
        -> ``context-repos/<guid>/cortex/model.yaml``
    """
    if not file_path:
        return ""
    for scheme in ("s3://", "gs://", "azure://", "wasbs://", "abfss://"):
        if file_path.startswith(scheme):
            rest = file_path[len(scheme):]
            # drop the bucket/container segment
            _, _, key = rest.partition("/")
            return key
    # already a bare key
    return file_path.lstrip("/")
