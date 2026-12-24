#!/usr/bin/env python3
"""Read-only execution / trusted publication split for the Claude agent (claude publish v1.2).

Runs only from the default-branch workflow commit, never from the PR checkout.
Modes:
  preflight  verify the live PR against the gate's authorization.
  prepare    (read-only job, before Claude) pin the PR checkout to the authorized commit, record its
             tree and remove executable agent configuration from it.
  collect    (read-only job, after Claude) turn the working-tree edits into a bounded change manifest.
  publish    (publisher job, no Claude, no PR code) re-validate everything the manifest says and create one
             GitHub-signed commit on the existing PR head branch with the GraphQL `createCommitOnBranch`
             mutation and `expectedHeadOid` set to the authorized commit.

The manifest is untrusted input to `publish`. `expectedHeadOid` is an atomic compare-and-swap: GitHub
rejects the write unless the branch is exactly at the authorized commit, so a head that moved, was reset to
an ancestor or was force-pushed between the last check and the write is never overwritten. The mutation
only targets an existing branch: this script never creates a branch. Every failure exits 1 before any
write that matters.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

APPROVED_BASE_REF = 'main'
SHA_RE = re.compile(r'^[0-9a-f]{40}$')
REPO_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9._-]{1,100}$')
NUMBER_RE = re.compile(r'^[1-9][0-9]{0,9}$')
COMMENT_ID_RE = re.compile(r'^[1-9][0-9]{0,19}$')
API_PATH_RE = re.compile(r'^/[A-Za-z0-9._/%?=&+-]{1,500}$')
GITHUB_API_ORIGIN = 'https://api.github.com'
GITHUB_GRAPHQL_URL = 'https://api.github.com/graphql'
REQUEST_TIMEOUT = 20
MAX_FILES = 100
MAX_FILE_BYTES = 1 << 20
MAX_TOTAL_BYTES = 5 << 20
MAX_PATH_CHARS = 500
FILE_MODES = {'100644', '100755'}
SKIP_DIRS = {'.git', '__pycache__', 'node_modules', '.pytest_cache'}
# Executable or startup configuration: removed from the checkout before Claude runs and never published.
CONFIG_COMPONENTS = {'.git', '.claude', '.husky'}
CONFIG_ROOT_FILES = {'.mcp.json', '.claude.json', '.gitmodules', '.ripgreprc', 'bunfig.toml', '.npmrc',
                     'claude.local.md'}
# Never published even though Claude may read them: workflows, scripts and agent instructions.
# AGENTS.md (root and nested, all case variants) is agent instruction/configuration that the
# Claude agent must never be able to inject or rewrite through the publish flow.
PROTECTED_NAMES = {'claude.md', 'claude.local.md', 'agents.md'}


class Denied(Exception):
    pass


# ---------------------------------------------------------------------------- paths


def is_executable_config(path: str) -> bool:
    parts = [p.lower() for p in path.split('/')]
    return bool(CONFIG_COMPONENTS & set(parts)) or (len(parts) == 1 and parts[0] in CONFIG_ROOT_FILES)


def is_protected(path: str) -> bool:
    parts = [p.lower() for p in path.split('/')]
    return parts[0] == '.github' or is_executable_config(path) or parts[-1] in PROTECTED_NAMES


def validate_path(path: object) -> str:
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_CHARS:
        raise Denied('invalid change path')
    if path.startswith('/') or '\\' in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise Denied(f'unsafe change path {path!r}')
    if any(part in ('', '.', '..') for part in path.split('/')):
        raise Denied(f'unsafe change path {path!r}')
    if is_protected(path):
        raise Denied(f'change touches a protected path: {path}')
    return path


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()  # noqa: S324 - git object id


# ---------------------------------------------------------------------------- environment


def target_from_env() -> dict:
    target = {
        'repository': os.environ.get('CLAUDE_GUARD_REPOSITORY', ''),
        'number': os.environ.get('CLAUDE_GUARD_NUMBER', ''),
        'head_ref': os.environ.get('CLAUDE_GUARD_HEAD_REF', ''),
        'authorized_sha': os.environ.get('CLAUDE_GUARD_AUTHORIZED_SHA', ''),
        'comment_id': os.environ.get('CLAUDE_GUARD_COMMENT_ID', ''),
    }
    if not REPO_RE.fullmatch(target['repository']) \
            or not NUMBER_RE.fullmatch(target['number']) \
            or not SHA_RE.match(target['authorized_sha']) \
            or not re.fullmatch(r'[A-Za-z0-9._/-]{1,255}', target['head_ref']) \
            or (target['comment_id'] and not COMMENT_ID_RE.fullmatch(target['comment_id'])):
        raise Denied('guard target is missing or malformed')
    target['number'] = int(target['number'])
    return target


def runner_path(env_name: str, default_rel: str) -> str:
    explicit = os.environ.get(env_name)
    if explicit:
        return explicit
    base = os.environ.get('RUNNER_TEMP')
    if not base:
        raise Denied(f'{env_name} and RUNNER_TEMP are both unset')
    return os.path.join(base, default_rel)


def workdir() -> str:
    explicit = os.environ.get('CLAUDE_PUBLISH_WORKDIR')
    if explicit:
        return explicit
    workspace = os.environ.get('GITHUB_WORKSPACE')
    if not workspace:
        raise Denied('CLAUDE_PUBLISH_WORKDIR and GITHUB_WORKSPACE are both unset')
    return os.path.join(workspace, 'pr')


# ---------------------------------------------------------------------------- GitHub API


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all 30x redirects so Authorization headers can never be forwarded off-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Denied(f'GitHub API redirect ({code}) refused')


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def validated_github_endpoints() -> tuple[str, str]:
    """Return validated (rest_base, graphql_url) without allowing untrusted API hosts.

    Production (including any GITHUB_ACTIONS=true run) strictly pins https://api.github.com.
    Local subprocess unit tests may opt into http://127.0.0.1:<port> only when
    GITHUB_ACTIONS != 'true' and CLAUDE_PUBLISH_TEST_LOOPBACK == '1'.
    """
    raw = os.environ.get('GITHUB_API_URL', GITHUB_API_ORIGIN).strip()
    if not raw or any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw):
        raise Denied('GITHUB_API_URL is malformed')
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        raise Denied('GITHUB_API_URL is malformed') from None
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise Denied('GITHUB_API_URL contains disallowed URL components')

    path = parsed.path.rstrip('/')
    if parsed.scheme == 'https' and (parsed.hostname or '').lower() == 'api.github.com' \
            and port in (None, 443) and path == '':
        return GITHUB_API_ORIGIN, GITHUB_GRAPHQL_URL

    allow_loopback = (
        os.environ.get('GITHUB_ACTIONS', '').lower() != 'true'
        and os.environ.get('CLAUDE_PUBLISH_TEST_LOOPBACK') == '1'
    )
    if allow_loopback and parsed.scheme == 'http' and parsed.hostname == '127.0.0.1' \
            and isinstance(port, int) and 1 <= port <= 65535 and path in ('', '/api/v3'):
        origin = f'http://127.0.0.1:{int(port)}'
        if path == '/api/v3':
            return f'{origin}/api/v3', f'{origin}/api/graphql'
        return origin, f'{origin}/graphql'

    raise Denied('GITHUB_API_URL must be https://api.github.com')


def api(method: str, path: str, body: object = None) -> tuple[int, object]:
    token = os.environ.get('CLAUDE_GUARD_TOKEN', '')
    if not token:
        raise Denied('guard token unavailable')
    if not API_PATH_RE.fullmatch(path) or '..' in path.split('/'):
        raise Denied('GitHub API path is invalid')
    base, _graphql_url = validated_github_endpoints()
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data=data, method=method, headers={
        'Authorization': f'Bearer {token}',
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'Content-Type': 'application/json',
    })
    try:
        with _NO_REDIRECT_OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404 and method == 'GET':
            return 404, None
        raise Denied(f'GitHub API returned {error.code} for {method} {path}')


def graphql(query: str, variables: dict) -> dict:
    """POST one GraphQL operation. Transport errors and GraphQL errors both raise Denied."""
    _base, graphql_url = validated_github_endpoints()
    token = os.environ.get('CLAUDE_GUARD_TOKEN', '')
    if not token:
        raise Denied('guard token unavailable')
    request = urllib.request.Request(graphql_url, data=json.dumps({'query': query, 'variables': variables}).encode(),
                                     method='POST', headers={'Authorization': f'Bearer {token}',
                                                             'Content-Type': 'application/json'})
    try:
        with _NO_REDIRECT_OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        raise Denied(f'GitHub GraphQL returned {error.code}')
    if not isinstance(payload, dict) or payload.get('errors') or not isinstance(payload.get('data'), dict):
        raise Denied('GitHub rejected the commit (head moved, branch missing or write refused); nothing was changed')
    return payload['data']


def check_live(pr: object, base_branch: object, head_ref_obj: object, target: dict) -> None:
    """Raise Denied unless the live state still matches the authorization exactly."""
    if not isinstance(pr, dict):
        raise Denied('pull request unavailable')
    repo, expected = target['repository'], target['authorized_sha']
    head, base = pr.get('head') or {}, pr.get('base') or {}
    if pr.get('state') != 'open' or pr.get('merged') is True:
        raise Denied('pull request is closed or merged')
    if pr.get('number') != target['number']:
        raise Denied('pull request number changed')
    if (head.get('repo') or {}).get('full_name') != repo or (base.get('repo') or {}).get('full_name') != repo:
        raise Denied('pull request head or base left this repository')
    if head.get('ref') != target['head_ref']:
        raise Denied('pull request head branch changed')
    if base.get('ref') != APPROVED_BASE_REF:
        raise Denied(f'pull request base is not the approved {APPROVED_BASE_REF} branch')
    if not isinstance(base_branch, dict) or base_branch.get('name') != APPROVED_BASE_REF \
            or base_branch.get('protected') is not True:
        raise Denied(f'approved base {APPROVED_BASE_REF} is not protected')
    if head.get('sha') != expected:
        raise Denied('pull request head moved since authorization')
    if not isinstance(head_ref_obj, dict) or head_ref_obj.get('ref') != f"refs/heads/{target['head_ref']}" \
            or (head_ref_obj.get('object') or {}).get('sha') != expected:
        raise Denied('head branch is missing or not at the authorized commit; refusing to create or move it')


def live_check(target: dict) -> None:
    repo = target['repository']
    _s, pr = api('GET', f"/repos/{repo}/pulls/{target['number']}")
    _s, base_branch = api('GET', f'/repos/{repo}/branches/{APPROVED_BASE_REF}')
    _s, head_ref_obj = api('GET', f"/repos/{repo}/git/ref/heads/{urllib.parse.quote(target['head_ref'], safe='/')}")
    check_live(pr, base_branch, head_ref_obj, target)


# ---------------------------------------------------------------------------- read-only job


def git(*args: str) -> bytes:
    return subprocess.run(['git', *args], check=True, capture_output=True, timeout=120).stdout


def mode_preflight() -> int:
    live_check(target_from_env())
    print('claude publish: preflight ok')
    return 0


def mode_prepare() -> int:
    target, root = target_from_env(), workdir()
    if git('-C', root, 'rev-parse', 'HEAD').decode().strip() != target['authorized_sha']:
        raise Denied('PR checkout is not at the authorized commit')
    snapshot = {}
    for entry in git('-C', root, 'ls-files', '-s', '-z').split(b'\0'):
        if entry:
            meta, path = entry.decode().split('\t', 1)
            mode, sha, _stage = meta.split(' ')
            snapshot[path] = [mode, sha]
    with open(runner_path('CLAUDE_PUBLISH_SNAPSHOT', 'claude-snapshot.json'), 'w', encoding='utf-8') as handle:
        json.dump(snapshot, handle)
    # Record exactly which executable-config files preparation removes from the checkout. The
    # collect stage excuses only these recorded, intentionally-removed deletions; it never
    # blanket-excuses every path matching is_executable_config, so agent-initiated changes after
    # preparation cannot exploit the deletion exception.
    removed = []
    for path in snapshot:
        if is_executable_config(path) and os.path.lexists(os.path.join(root, path)):
            os.remove(os.path.join(root, path))
            removed.append(path)
    with open(runner_path('CLAUDE_PUBLISH_REMOVED', 'claude-removed.json'), 'w', encoding='utf-8') as handle:
        json.dump({'removed': sorted(removed)}, handle)
    print(f'claude publish: prepared {len(snapshot)} tracked paths; removed {len(removed)} executable config files')
    return 0


def emit_output(name: str, value: str) -> None:
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(f'{name}={value}\n')


def mode_collect() -> int:
    target, root = target_from_env(), workdir()
    with open(runner_path('CLAUDE_PUBLISH_SNAPSHOT', 'claude-snapshot.json'), encoding='utf-8') as handle:
        snapshot = json.load(handle)
    seen: set[str] = set()
    changes, total = [], 0
    # Only executable-config files that prepare actually removed are sanctioned deletions.
    sanctioned: set[str] = set()
    removed_path = runner_path('CLAUDE_PUBLISH_REMOVED', 'claude-removed.json')
    if os.path.exists(removed_path):
        with open(removed_path, encoding='utf-8') as handle:
            sanctioned = set(json.load(handle).get('removed', []))
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files + [d for d in dirs if os.path.islink(os.path.join(current, d))]):
            full = os.path.join(current, name)
            rel = os.path.relpath(full, root).replace(os.sep, '/')
            seen.add(rel)
            info = os.lstat(full)
            if os.path.islink(full):
                # A symlink at a protected path is a traversal vector: reject it whether it is new,
                # changed or pre-existing. It is never published.
                if is_protected(rel):
                    raise Denied(f'protected path cannot be a symlink: {rel}')
                if snapshot.get(rel) != ['120000', blob_sha(os.readlink(full).encode())]:
                    raise Denied(f'symlink added or changed: {rel}')
                continue
            if not os.path.isfile(full):
                raise Denied(f'special file in working tree: {rel}')
            if info.st_size > MAX_FILE_BYTES:
                raise Denied(f'file too large: {rel}')
            with open(full, 'rb') as handle:
                data = handle.read()
            mode = '100755' if info.st_mode & 0o100 else '100644'
            if snapshot.get(rel) == [mode, blob_sha(data)]:
                continue  # unchanged: not a change
            if is_protected(rel):
                # Protected changes are never silently dropped: fail the whole collection so the
                # publisher job never runs and no manifest containing them can be produced.
                raise Denied(f'change touches a protected path: {rel}')
            total += len(data)
            changes.append({'op': 'upsert', 'path': rel, 'mode': mode,
                            'content_b64': base64.b64encode(data).decode()})
    for rel, (mode, _sha) in sorted(snapshot.items()):
        if rel in seen or mode == '160000':
            continue
        if SKIP_DIRS & set(rel.split('/')):
            continue  # the walk never enters these directories, so absence proves nothing about deletion
        if is_protected(rel):
            # The prepare stage sanitizes executable configuration out of the checkout; only those
            # deletions that prepare recorded as intentionally removed are sanctioned and never
            # published. Every other protected deletion (AGENTS.md, workflows, ...) or any
            # executable-config deletion that prepare did not record is hostile: reject the whole
            # operation so no manifest can be produced.
            if rel in sanctioned and is_executable_config(rel):
                continue
            raise Denied(f'protected path deleted: {rel}')
        if mode not in FILE_MODES:
            raise Denied(f'symlink deleted: {rel}')
        changes.append({'op': 'delete', 'path': rel})
    if len(changes) > MAX_FILES or total > MAX_TOTAL_BYTES:
        raise Denied('change set exceeds the publishing limits')
    manifest = {'authorized_sha': target['authorized_sha'], 'head_ref': target['head_ref'],
                'number': target['number'], 'changes': sorted(changes, key=lambda c: c['path'])}
    out = runner_path('CLAUDE_PUBLISH_CHANGES', 'claude-changes/changes.json')
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, 'w', encoding='utf-8') as handle:
        json.dump(manifest, handle)
    emit_output('has_changes', 'true' if changes else 'false')
    print(f'claude publish: {len(changes)} publishable changes')
    return 0


# ---------------------------------------------------------------------------- publisher job


def validate_manifest(doc: object, target: dict) -> list[dict]:
    """Treat the manifest as hostile: bind it to this authorization and bound every field."""
    if not isinstance(doc, dict) or set(doc) != {'authorized_sha', 'head_ref', 'number', 'changes'}:
        raise Denied('manifest has unexpected shape')
    if doc['authorized_sha'] != target['authorized_sha'] or doc['head_ref'] != target['head_ref'] \
            or doc['number'] != target['number']:
        raise Denied('manifest does not match this authorization')
    changes = doc['changes']
    if not isinstance(changes, list) or not changes or len(changes) > MAX_FILES:
        raise Denied('manifest change count is outside the allowed range')
    seen, total, out = set(), 0, []
    for change in changes:
        if not isinstance(change, dict):
            raise Denied('malformed change entry')
        path = validate_path(change.get('path'))
        if path in seen:
            raise Denied(f'duplicate change path {path}')
        seen.add(path)
        if change.get('op') == 'delete' and set(change) == {'op', 'path'}:
            out.append({'op': 'delete', 'path': path})
        elif change.get('op') == 'upsert' and set(change) == {'op', 'path', 'mode', 'content_b64'} \
                and change['mode'] in FILE_MODES and isinstance(change['content_b64'], str):
            try:
                data = base64.b64decode(change['content_b64'], validate=True)
            except (binascii.Error, ValueError):
                raise Denied(f'invalid content encoding for {path}')
            if len(data) > MAX_FILE_BYTES:
                raise Denied(f'file too large: {path}')
            total += len(data)
            out.append({'op': 'upsert', 'path': path, 'mode': change['mode'], 'content_b64': change['content_b64']})
        else:
            raise Denied(f'unsupported change for {path}')
    if total > MAX_TOTAL_BYTES:
        raise Denied('manifest exceeds the total size limit')
    return out


COMMIT_MUTATION = (
    'mutation($input: CreateCommitOnBranchInput!) { createCommitOnBranch(input: $input) '
    '{ commit { oid signature { isValid } } } }')


def mode_publish() -> int:
    target = target_from_env()
    with open(runner_path('CLAUDE_PUBLISH_CHANGES', 'claude-changes/changes.json'), encoding='utf-8') as handle:
        changes = validate_manifest(json.load(handle), target)
    # createCommitOnBranch cannot set the executable bit; refuse rather than silently drop it.
    if any(c['op'] == 'upsert' and c['mode'] != '100644' for c in changes):
        raise Denied('executable-mode changes cannot be published by this job')
    live_check(target)
    repo, sha = target['repository'], target['authorized_sha']
    additions = [{'path': c['path'], 'contents': c['content_b64']} for c in changes if c['op'] == 'upsert']
    deletions = [{'path': c['path']} for c in changes if c['op'] == 'delete']
    comment = f" from comment {target['comment_id']}" if target['comment_id'] else ''
    live_check(target)  # last read before the write; expectedHeadOid below is the atomic guard
    data = graphql(COMMIT_MUTATION, {'input': {
        'branch': {'repositoryNameWithOwner': repo, 'branchName': target['head_ref']},
        'message': {'headline': f'claude: apply requested changes{comment}',
                    'body': 'Published by the claude-agent publisher job.'},
        'expectedHeadOid': sha,
        'fileChanges': {'additions': additions, 'deletions': deletions},
    }})
    commit = ((data.get('createCommitOnBranch') or {}).get('commit') or {})
    commit_id = commit.get('oid', '')
    if not SHA_RE.match(commit_id):
        raise Denied('commit creation returned no oid')
    if (commit.get('signature') or {}).get('isValid') is not True:
        raise Denied(f'commit {commit_id[:10]} was created but is not GitHub-verified; review the branch')
    print(f'claude publish: committed {target["head_ref"]} {sha[:10]} -> {commit_id[:10]} ({len(changes)} files)')
    return 0


MODES = {'preflight': mode_preflight, 'prepare': mode_prepare, 'collect': mode_collect, 'publish': mode_publish}


def main(argv: list[str]) -> int:
    try:
        if len(argv) != 2 or argv[1] not in MODES:
            raise Denied('unknown mode')
        return MODES[argv[1]]()
    except Denied as error:
        print(f'::error::claude publish: {error}', file=sys.stderr)
    except Exception as error:  # noqa: BLE001 - fail closed on anything unexpected
        print(f'::error::claude publish: failed closed ({type(error).__name__})', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
