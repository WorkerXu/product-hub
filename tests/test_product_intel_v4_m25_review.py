"""M2.5 contracts exercised against real SQLite transactions, with fictional fixtures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
import hashlib
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.product_intel_routes import create_product_intel_router
from test_product_intel_v4_m2_phase_c import (
    _make_item_entry,
    _setup_synth_env,
    _make_test_app,
    _build_synthetic_bundle,
    _write_synthetic_lexicon,
)
from product_intel.v4_profile import import_v4_bundle_to_store
from product_intel.store import ProductIntelStore
from product_intel.service import ProductIntelService
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import compile_m2_release
from product_intel.v4_lexicon import load_v4_public_lexicon
from product_intel.v4_review_vote import _get_release_target_index
from product_intel.v4_grouping import restore_m1_base_attributes
import product_intel.v4_review_release as rr
from scripts import v4_review_cli

ROOT = "/desktop/product-intel"
API = ROOT + "/review"
BRAND = dict(code="brand", status="ok", value="星辉", rawValue="星辉", conceptId="brand_alpha")


def setup(path, count=1, multi=False, guards=False):
    if multi or guards:
        lex = _write_synthetic_lexicon(path / "lex")
        if guards:
            manifest = json.loads((lex / "manifest.json").read_text())
            concepts = json.loads((lex / "concepts.json").read_text())
            concepts["retired_concepts"] = [
                dict(
                    concept_id="retired_1",
                    attr="series",
                    original_canonical_name="旧月桂",
                    original_surfaces=["古月桂"],
                    original_synonyms=["前月桂"],
                    brand_scope=["brand_alpha"],
                    rule_id="R6.5",
                    reason="虚构退役原因",
                )
            ]
            rules = json.loads((lex / "normalization_and_rules.json").read_text())
            rules["rules"].append(
                dict(rule_id="R6.5", params=dict(logo_marks=[dict(surface="星形标", brand_scope=["brand_alpha"])]))
            )
            for name, obj in (("concepts.json", concepts), ("normalization_and_rules.json", rules)):
                (lex / name).write_text(json.dumps(obj))
                manifest["files"][name]["sha256"] = hashlib.sha256((lex / name).read_bytes()).hexdigest()
            (lex / "manifest.json").write_text(json.dumps(manifest))
        bundle = _build_synthetic_bundle(lex)
        if multi:
            next(a for a in bundle["rootAttributes"] if a["code"] == "material")["multiValue"] = True
        store = ProductIntelStore(path / "store")
        profile, comp = import_v4_bundle_to_store(store, bundle, import_vocab=False)
    else:
        store, profile, comp, lex = _setup_synth_env(path)
    pid = profile["id"]
    base = compile_m2_release(dict(releaseId="base", lexiconDir=str(lex)), profile=comp)
    entries = []
    for i in range(count):
        raw = "月桂别名" if i % 2 == 0 else "长桥月桂"
        attrs = dict(brand=BRAND, series=dict(code="series", status="missing", value=None, rawValue=None))
        category, field, oov = "箱包", "title", []
        if multi:
            raw = "月桂别名"
            if i == 2:
                category = "腕表"
            if i == 3:
                field = "alias_name"
            if i == 4:
                field = ""
            if i == 5:
                attrs.pop("brand")
            if i == 6:
                attrs["brand"] = dict(BRAND, status="unverifiable")
            if i == 7:
                attrs["brand"] = dict(BRAND, conceptId="brand_beta", value="月影")
            values = [raw, "长桥月桂"] if i != 1 else []
            attrs["material"] = dict(
                code="material", status="ok", rawValue=["原始材质", raw], value=values, values=values, sourceField=field
            )
            if i == 1:
                oov = [dict(attrCode="material", rawValue=raw, sourceField=field, span=raw)]
        entries.append(
            _make_item_entry(
                compiled=comp,
                m2_release=base,
                record_id=f"i{i:03}",
                category=category,
                attributes=attrs,
                field_texts={field: "结构化原子" if multi and i == 0 else raw, "brand_name": "星辉"},
                oov_evidences=oov,
            )
        )
    commit_v4_chunk(store, profile_id=pid, profile_version=1, m2_release=base, items=entries, seed_declared_groups=True)
    with closing(store._connect()) as conn, conn:
        for i, (section, vote, guard) in enumerate(
            [
                ("agree_approve", "agree", None),
                ("disagree", "disagree", None),
                ("cross_brand_or_multi", "disagree", "cross_brand_confusion"),
                ("cross_brand_or_multi", "disagree", "same_brand_multi_target"),
                ("agree_reject", "agree", None),
                ("abstain", "abstain", None),
                ("screened_out", "screened_out", None),
                ("invalid", "agree", None),
                ("abstain", "pending", None),
            ]
        ):
            surface = "月桂别名" if not i else f"北辰写法{i}"
            detail = {"agreedAction": "reject" if i == 4 else "approve_alias", "reasons": []}
            if guard:
                detail["guardConflictType"] = guard
            conn.execute(
                """INSERT INTO pi_v4_review_candidate
            (id,profile_id,batch_id,attr_code,brand_scope,normalized_surface,raw_surface,vote_status,vote_detail_json,
            queue_section,representative_samples_json,sample_count,suggested_target_concept_id,created_at,updated_at)
            VALUES(?,?,'batch',?,'brand_alpha',?,?,?,?,?,?,1,'series_alpha_star','a','a')""",
                (
                    f"c{i}",
                    pid,
                    "material" if multi else "series",
                    surface,
                    surface,
                    vote,
                    json.dumps(detail),
                    section,
                    json.dumps([dict(category="箱包", sourceField="title", span=surface)]),
                ),
            )
    return store, pid, comp, base, entries


def client_for(store):
    tc = TestClient(_make_test_app(store))
    tc.headers["X-Product-Hub-CSRF"] = tc.get(ROOT + "/csrf-token").json()["csrfToken"]
    return tc


def batch(pid, ids=("c0",), version=1, key="dec"):
    return dict(
        profileId=pid,
        baseReleaseId="base",
        candidateIds=list(ids),
        expectedRowVersions=dict.fromkeys(ids, version),
        idempotencyKey=key,
    )


def concept(pid, **kw):
    return {
        **batch(pid),
        **dict(
            attrCode="series",
            brandScope="brand_alpha",
            canonicalName="长桥月桂",
            applicableCategories=["箱包"],
            reason="新",
        ),
        **kw,
    }


def ok(response, expected=200):
    assert response.status_code == expected, response.text[:1600]
    return response.json()


def preview(tc, pid, base="base", target="v2", mode="publish", **kw):
    return ok(
        tc.post(
            API + "/releases/preview",
            json=dict(profileId=pid, baseReleaseId=base, targetReleaseId=target, mode=mode, **kw),
        )
    )


def execute(tc, pid, p, async_=False, key=None):
    payload = dict(
        profileId=pid,
        baseReleaseId=p["baseReleaseId"],
        previewFingerprint=p["previewFingerprint"],
        idempotencyKey=key or "exec" + str(p["profileChangeSeq"]),
        asyncExecution=async_,
    )
    url = API + "/releases"
    if p["mode"] == "publish":
        payload.update(releaseId=p["toReleaseId"])
    else:
        url += "/" + p["toReleaseId"] + "/rollback"
    return tc.post(url, json=payload)


def test_t1_ai_and_human(tmp_path):
    store, pid, comp, base, _ = setup(tmp_path)
    tc = client_for(store)
    common = dict(profile_id=pid, operator="alice", action="approve", idempotency_key="ai")
    cli = [
        "decide",
        "--store-dir",
        str(store.data_dir),
        "--operator",
        "alice",
        "--action",
        "approve",
        "--profile-id",
        pid,
        "--idempotency-key",
        "cli",
        "--candidate-ids",
    ]
    for i in (1, 2, 3, 7, 8):
        with pytest.raises(rr.ReviewForbiddenError):
            rr.submit_review_decisions(store, candidate_ids=["c0", f"c{i}"], **common)
        with pytest.raises(rr.ReviewForbiddenError):
            v4_review_cli.main(cli + [f"c{i}"])
        with pytest.raises(rr.ReviewForbiddenError):
            rr.create_profile_concept_and_approve(
                store,
                profile_id=pid,
                base_release_id="base",
                operator="alice",
                idempotency_key="new",
                candidate_ids=[f"c{i}"],
                attr_code="series",
                canonical_name="秋雨",
                brand_scope="brand_alpha",
                applicable_categories=["箱包"],
                reason="新",
            )
    assert store.get_review_candidate("c0")["rowVersion"] == 1
    with pytest.raises(SystemExit):
        v4_review_cli.main(cli + ["c0", "--operator-type", "human"])
    assert v4_review_cli.main(cli + ["c0"]) == 0
    c = store.get_review_candidate("c0")
    assert (c["spotCheckStatus"], c["decisionOperator"], c["decisionOperatorType"]) == (
        "pending_spot_check",
        "cli:alice",
        "ai",
    )
    info = ok(tc.get(API + "/status", params=dict(profileId=pid)))
    assert info["pendingPublish"]["pendingSpotCheckCount"] == 1
    assert info["operator"]["currentOperator"] == "本机未认证"
    q = ok(
        tc.get(
            API + "/candidates",
            params=dict(
                profileId=pid,
                reviewStatus="all",
                includeSamples=False,
                spotCheckStatus="pending_spot_check",
                q="月桂",
                sortBy="updated_at",
            ),
        )
    )
    assert q["total"] == 1 and "representativeSamples" not in q["candidates"][0]
    assert ok(tc.get(API + "/candidates/c0"))["representativeSamples"]
    assert ok(
        tc.get(API + "/concepts", params=dict(profileId=pid, attrCode="series", brandScope="brand_alpha", q="星耀"))
    )["total"]
    assert not ok(
        tc.get(API + "/concepts", params=dict(profileId=pid, attrCode="series", brandScope="brand_beta", q="星耀"))
    )["total"]
    a = ok(tc.post(API + "/spot-check", json=batch(pid, version=2, key="check")))
    assert store.get_review_candidate("c0")["spotCheckStatus"] == "human_verified"
    assert (
        store.get_job(a["jobId"])["jobParams"]["candidateTransitions"][0]["beforeSpotCheckStatus"]
        == "pending_spot_check"
    )
    payload = dict(**batch(pid, ids=[f"c{i}" for i in range(7)]), action="approve")
    assert (
        ok(tc.post(API + "/decisions", json=dict(payload, operatorType="human")), 422)["detail"]["code"]
        == "extra_forbidden"
    )
    assert ok(tc.post(API + "/decisions", json=payload), 409)["detail"]["code"] == "candidate_version_conflict"
    payload["expectedRowVersions"]["c0"] = 3
    a = ok(tc.post(API + "/decisions", json=payload))
    assert ok(tc.post(API + "/decisions", json=payload))["idempotentReplay"]
    ok(tc.post(API + "/decisions", json=dict(payload, reason="改")), 409)
    trans = store.get_job(a["jobId"])["jobParams"]["candidateTransitions"]
    assert len(trans) == 7 and trans[0]["beforeDecision"]["decisionOperatorType"] == "ai"
    assert all(
        t["afterDecision"]["decisionOperatorType"] == "human"
        and t["afterDecision"]["spotCheckStatus"] == "not_required"
        for t in trans
    )
    ok(tc.post(API + "/decisions", json=dict(payload, candidateIds=["c0"] * 501)), 422)


def test_t4_state_machine_and_preview(tmp_path):
    store, pid, comp, base, entries = setup(tmp_path, 85)
    tc = client_for(store)

    def state():
        with closing(store._connect()) as c:
            return tuple(
                c.execute("SELECT status,revision FROM pi_v4_profile_concepts WHERE profile_id=?", (pid,)).fetchone()
            )

    new = concept(pid)
    create = API + "/concepts"
    for patch in (
        dict(reason=" "),
        dict(applicableCategories=[]),
        dict(allowedFields=["bogus"]),
        dict(lowFrequencyOverride=True),
    ):
        ok(tc.post(create, json=dict(new, **patch)), 422)
    ok(tc.post(create, json=dict(new, canonicalName="星耀")), 409)
    first = ok(tc.post(create, json=new))
    assert state() == ("staged", 1)
    assert store.get_review_candidate("c0")["rowVersion"] == 2
    ok(tc.post(create, json=dict(new, **batch(pid, version=2, key="dup"))), 409)
    ok(tc.post(API + "/decisions", json=dict(**batch(pid, version=2, key="reject"), action="reject")))
    assert state() == ("withdrawn", 1)
    reused = ok(tc.post(create, json=dict(new, **batch(pid, version=3, key="reuse"))))
    assert reused["conceptId"] == first["conceptId"] and reused["reusedWithdrawnConcept"] and state() == ("staged", 2)
    assert ok(tc.post(create, json=new))["idempotentReplay"]
    p = preview(tc, pid)
    assert p["actuallyChangedItems"] == 85
    added = p["profileConceptsDiff"]["added"][0]
    assert added["matchedFromSelectedCandidatesCount"] == 43 and added["extraMatchedByCanonicalRuleCount"] == 42
    est = preview(tc, pid, exactPreviewMaxItems=20)
    assert est == preview(tc, pid, exactPreviewMaxItems=20)
    assert est["affectedUpperBound"] == 85 and est["estimated"] and est["sampleSize"] == 85
    assert "actuallyChangedItems" not in est and all(g["isEstimated"] for g in est["affectedGroupsTop"])
    assert est["profileConceptsDiff"]["added"][0]["isEstimated"] and "95%" not in str(est)
    result = ok(execute(tc, pid, p))
    assert result["chunksProcessed"] == 3 and result["equivalenceCheck"]["equivalent"]
    assert state() == ("active", 2)
    assert store.get_review_candidate("c0")["decidedReleaseId"] == "v2"
    groups = ok(tc.get(ROOT + "/groups", params=dict(profileId=pid, attrCode="series")))["groups"]
    assert len(groups) == 1 and groups[0]["hitCount"] == 85 and groups[0]["isProfileConcept"]
    ok(tc.post(create, json={**new, **batch(pid, ids=["c1"], key="dup2"), "baseReleaseId": "v2"}), 409)
    for src, dest, status in (("v2", "base", "withdrawn"), ("base", "v2", "active"), ("v2", "base", "withdrawn")):
        rb = ok(execute(tc, pid, preview(tc, pid, src, dest, "rollback")))
        assert rb["chunksProcessed"] == 3 and rb["equivalenceCheck"]["equivalent"]
        assert state()[0] == status
        assert store.get_review_candidate("c0")["decidedReleaseId"] == "v2"
    newer = ok(
        tc.post(create, json=dict(new, **batch(pid, ids=["c1"], key="reuse3"), applicableCategories=["箱包", "腕表"]))
    )
    assert newer["conceptId"] == first["conceptId"] and newer["revision"] == 3
    assert ok(execute(tc, pid, preview(tc, pid, target="v3")))["equivalenceCheck"]["equivalent"]
    assert state() == ("active", 3)
    assert len(ok(tc.get(API + "/releases", params={"profileId": pid}))["releases"]) == 3
    assert ok(tc.get(API + "/releases/v2"))["snapshot"]["profileConcepts"][0]["applicableCategories"] == ["箱包"]


def test_t4_multivalue_and_zero_declared(tmp_path):
    store, pid, comp, base, entries = setup(tmp_path, 8, multi=True)
    tc = client_for(store)

    def attrs():
        with closing(store._connect()) as db:
            return [
                json.loads(r[0]) for r in db.execute("SELECT attributes_json FROM pi_items ORDER BY source_record_id")
            ]

    before = attrs()
    ok(tc.post(API + "/concepts", json=concept(pid, attrCode="material")))
    ok(
        tc.post(
            API + "/concepts",
            json=concept(pid, **batch(pid, ids=["c1"], key="zero"), canonicalName="北宇未见", attrCode="material"),
        )
    )
    result = ok(execute(tc, pid, preview(tc, pid)))
    assert result["equivalenceCheck"]["equivalent"]
    after = attrs()
    for i in range(8):
        if i < 2:
            slot = after[i]["material"]
            assert slot["value"] == slot["values"] == ["长桥月桂"]
            assert slot["rawValue"] == before[i]["material"]["rawValue"]
            assert slot["_m1OriginalSlot"] == before[i]["material"]
        else:
            assert after[i]["material"] == before[i]["material"]
        assert restore_m1_base_attributes(after[i])["material"] == before[i]["material"]
    groups = store.list_groups(profile_id=pid, attr_code="material")
    assert sorted(g["hitCount"] for g in groups) == [0, 2]
    ok(execute(tc, pid, preview(tc, pid, "v2", "base", "rollback")))
    assert attrs() == before
    assert [(g["status"], g["hitCount"]) for g in store.list_groups(profile_id=pid, attr_code="material")] == [
        ("pending", 1)
    ]


def test_t3_async_failure_retry_and_rollback(tmp_path, monkeypatch):
    store, pid, *_ = setup(tmp_path, 85)
    tc = client_for(store)
    ok(tc.post(API + "/concepts", json=concept(pid)))

    def job(jid):
        for _ in range(500):
            r = ok(tc.get(ROOT + "/jobs/" + jid))
            if r["status"] in ("completed", "failed"):
                return r
            time.sleep(0.01)
        pytest.fail("job did not terminate")

    real = rr.verify_release_equivalence_against_full_rebuild
    calls = []

    def verify(*args, **kwargs):
        calls.append(kwargs["target_release"].release_id)
        return dict(equivalent=False, diffs=["test"], diffCount=1)

    monkeypatch.setattr(rr, "verify_release_equivalence_against_full_rebuild", verify)
    for path in ("/releases", "/releases/base/rollback"):
        payload = dict(profileId=pid, baseReleaseId="base", idempotencyKey="x")
        assert ok(tc.post(API + path, json=payload), 422)["detail"]["code"] == "preview_fingerprint_required"
        for extra in (dict(verifyEquivalence=False), dict(operatorType="human")):
            r = tc.post(API + path, json=dict(payload, previewFingerprint="x", **extra))
            assert ok(r, 422)["detail"]["code"] == "extra_forbidden"
    p = preview(tc, pid)
    r = ok(execute(tc, pid, p, True), 202)
    j = job(r["jobId"])
    assert j["verificationFailed"] and j["status"] == "failed" and j["equivalenceCheck"]["diffs"] == ["test"]
    assert j["totalChunks"] == j["chunksProcessed"] == 3
    assert store.get_profile_maintenance_state(pid)["activeReleaseId"] == "base"
    assert store.get_review_candidate("c0")["decidedReleaseId"] is None
    assert ok(tc.get(API + "/status", params=dict(profileId=pid)))["pendingPublish"]["stagedProfileConceptCount"] == 1
    ok(tc.get(API + "/candidates", params=dict(profileId=pid)), 503)
    ok(tc.get(API + "/candidates", params=dict(profileId=pid, allowDuringMaintenance=True)))
    ok(tc.get(API + "/candidates/c0"), 503)
    ok(tc.get(API + "/candidates/c0?allowDuringMaintenance=true"))
    assert ok(execute(tc, pid, preview(tc, pid)), 409)["detail"]["code"] == "equivalence_verification_failed"
    assert calls == ["v2", "v2"]
    monkeypatch.setattr(rr, "verify_release_equivalence_against_full_rebuild", real)
    retry = preview(tc, pid)
    assert job(ok(execute(tc, pid, retry, True), 202)["jobId"])["equivalenceCheck"]["equivalent"]
    assert store.get_profile_maintenance_state(pid)["activeReleaseId"] == "v2"
    monkeypatch.setattr(rr, "verify_release_equivalence_against_full_rebuild", verify)
    r = ok(execute(tc, pid, preview(tc, pid, "v2", "base", "rollback"), True), 202)
    assert job(r["jobId"])["verificationFailed"]
    assert store.get_profile_maintenance_state(pid)["activeReleaseId"] == "v2"
    assert (
        ok(execute(tc, pid, preview(tc, pid, "v2", "base", "rollback")), 409)["detail"]["code"]
        == "equivalence_verification_failed"
    )
    assert calls[-2:] == ["base", "base"]
    monkeypatch.setattr(rr, "verify_release_equivalence_against_full_rebuild", real)
    assert ok(execute(tc, pid, preview(tc, pid, "v2", "base", "rollback")))["equivalenceCheck"]["equivalent"]
    assert not store.get_profile_maintenance_state(pid)["maintenanceJobId"]


def test_t4_interrupted_chunks_and_restart(tmp_path):
    store, pid, *_ = setup(tmp_path, 85)
    tc = client_for(store)
    ok(tc.post(API + "/concepts", json=concept(pid)))

    def fail(idx, db):
        if idx == 1:
            db.execute("UPDATE pi_attributes SET label='not committed' WHERE profile_id=?", (pid,))
            raise RuntimeError("chunk2")

    for mode, src, dest in (("publish", "base", "v2"), ("rollback", "v2", "base")):
        p = preview(tc, pid, src, dest, mode)
        kw = {"release_id": dest} if mode == "publish" else {"target_release_id": dest}
        func = rr.publish_review_release if mode == "publish" else rr.rollback_review_release
        with pytest.raises(RuntimeError, match="chunk2"):
            func(
                store,
                profile_id=pid,
                base_release_id=src,
                preview_fingerprint=p["previewFingerprint"],
                idempotency_key="fail" + mode,
                operator="agent",
                inject_chunk_error_hook=fail,
                **kw,
            )
        state = store.get_profile_maintenance_state(pid)
        assert state["activeReleaseId"] == src and state["maintenanceJob"]["status"] == "failed"
        assert state["maintenanceJob"]["jobParams"]["chunksProcessed"] == 1
        jid = state["maintenanceJobId"]
        with closing(store._connect()) as conn, conn:
            assert (
                conn.execute("SELECT count(*) FROM pi_items WHERE last_success_release_id=?", (dest,)).fetchone()[0]
                == 32
            )
            assert not conn.execute("SELECT 1 FROM pi_attributes WHERE label='not committed'").fetchone()
            conn.execute("UPDATE pi_jobs SET status='running' WHERE id=?", (jid,))
        restarted = ProductIntelService(store.data_dir)
        assert restarted.store.get_job(jid)["status"] == "failed"
        assert restarted.store.get_profile_maintenance_state(pid)["maintenanceJobId"] == jid
        if mode == "publish":
            rb = ok(execute(tc, pid, preview(tc, pid, src, src, "rollback")))
            assert rb["equivalenceCheck"]["equivalent"] and rb["affectedItems"] >= 32
        done = ok(execute(tc, pid, preview(tc, pid, src, dest, mode)))
        assert (
            done["equivalenceCheck"]["equivalent"] and not store.get_profile_maintenance_state(pid)["maintenanceJobId"]
        )


def test_t5_all_tables_trigger_and_drift(tmp_path):
    store, pid, comp, base, entries = setup(tmp_path)
    tc = client_for(store)
    ok(tc.post(API + "/concepts", json=concept(pid)))
    other = store.create_profile(name="第二方案")["id"]
    tables = [
        "pi_items",
        "pi_item_observations",
        "pi_attr_groups",
        "pi_v4_group_totals",
        "pi_attr_aliases",
        "pi_profiles",
        "pi_tree_nodes",
        "pi_attributes",
        "pi_dataset_bindings",
        "pi_v4_release",
        "pi_v4_review_candidate",
        "pi_v4_profile_concepts",
        "pi_jobs",
    ]
    with closing(store._connect()) as conn:

        def seq(id_=pid):
            r = conn.execute("SELECT change_seq FROM pi_profile_state_seq WHERE profile_id=?", (id_,)).fetchone()
            return r[0] if r else None

        start = seq()
        store._migrate_schema_conn(conn)
        conn.commit()
        assert seq() == start
        assert (
            conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_seq_%'"
            ).fetchone()[0]
            == 39
        )
        for t in tables:
            key = "id" if t == "pi_profiles" else "profile_id"
            conn.execute("SAVEPOINT restore")
            cols = conn.execute(f"SELECT * FROM {t} WHERE {key}=?", (pid,)).fetchall()
            assert cols, t
            conn.execute(f"DELETE FROM {t} WHERE {key}=?", (pid,))
            assert seq() is None if t == "pi_profiles" else seq() > start
            deleted = seq()
            conn.executemany(f"INSERT INTO {t} VALUES(" + ",".join("?" * len(cols[0])) + ")", cols)
            assert seq() is not None if t == "pi_profiles" else seq() > deleted
            conn.execute("ROLLBACK TO restore")
            conn.execute("RELEASE restore")
            assert seq() == start
            if t != "pi_profiles":
                conn.execute("SAVEPOINT move")
                prev = seq(other)
                suffix = " AND parent_node_id IS NOT NULL" if t == "pi_tree_nodes" else ""
                conn.execute(f"UPDATE {t} SET profile_id=? WHERE profile_id=?" + suffix, (other, pid))
                assert seq() > start and seq(other) > prev
                conn.execute("ROLLBACK TO move")
                conn.execute("RELEASE move")
                assert seq() == start and seq(other) == prev
            p = preview(tc, pid)
            rb = preview(tc, pid, target="base", mode="rollback")
            conn.execute(f"UPDATE {t} SET {key}={key} WHERE {key}=?", (pid,))
            conn.commit()
            assert seq() > start
            start = seq()
            for plan in (p, rb):
                assert ok(execute(tc, pid, plan), 409)["detail"]["code"] == "preview_stale"
            assert seq() == start and not store.get_profile_maintenance_state(pid)["maintenanceJobId"]
            assert not store.get_v4_release("v2")
        p = preview(tc, pid)
        store.save_item(
            profile_id=pid,
            profile_version=1,
            input_text="",
            input_images=[],
            attributes={},
            groups={},
            discovered_attributes=[],
            trace={},
            content_hash="x",
            image_triggered=False,
        )
        assert ok(execute(tc, pid, p), 409)["detail"]["code"] == "preview_stale"
        p = preview(tc, pid)
        commit_v4_chunk(store, profile_id=pid, profile_version=1, items=entries, m2_release=base)
        assert ok(execute(tc, pid, p), 409)["detail"]["code"] == "preview_stale"
        with closing(store._connect()) as writer:
            for _ in range(4):
                p = preview(tc, pid)
                writer.execute("UPDATE pi_jobs SET processed=processed+1 WHERE profile_id=?", (pid,))
                writer.commit()
                assert ok(execute(tc, pid, p), 409)["detail"]["code"] == "preview_stale"


def test_t5_concurrent_snapshot_and_publish(tmp_path, monkeypatch):
    store, pid, *_ = setup(tmp_path, 5)
    tc = client_for(store)
    ok(tc.post(API + "/concepts", json=concept(pid)))
    before = preview(tc, pid)
    orig = rr._find_affected_item_keys_conn

    def race(conn, **kwargs):
        assert conn.in_transaction and conn.execute("PRAGMA query_only").fetchone()[0]
        with closing(store._connect()) as writer, writer:
            writer.execute("UPDATE pi_items SET bound_fields_json='{}',input_text='' WHERE profile_id=?", (pid,))
        return orig(conn, **kwargs)

    monkeypatch.setattr(rr, "_find_affected_item_keys_conn", race)
    assert preview(tc, pid) == before
    monkeypatch.setattr(rr, "_find_affected_item_keys_conn", orig)
    assert ok(execute(tc, pid, before), 409)["detail"]["code"] == "preview_stale"
    p = preview(tc, pid)
    barrier = Barrier(2)

    def publish(i):
        other = client_for(store)
        barrier.wait()
        return execute(other, pid, p, key=str(i)).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(publish, [1, 2])) == [200, 409]


def test_queue_cold_labels_match_compiled_release(tmp_path):
    store, pid, *_ = setup(tmp_path)
    service = ProductIntelService(store.data_dir)
    app = FastAPI()
    app.include_router(create_product_intel_router(service))
    with TestClient(app) as tc:
        params = dict(profileId=pid, includeSamples=False)
        service.clear_v4_caches()
        cold = ok(tc.get(API + "/candidates", params=params))
        assert cold["candidates"][0]["brandLabel"] == "星辉"
        assert not service._profile_cache
        service.warm_review_caches()
        assert service._profile_cache
        assert cold == ok(tc.get(API + "/candidates", params=params))
    service.store.close()
    store.close()


def test_t6_shared_cache_eviction(tmp_path):
    store, pid, comp, rel, _ = setup(tmp_path)
    service = ProductIntelService(store.data_dir)
    service.clear_v4_caches()

    def read():
        with closing(service.store._open_readonly_conn()) as conn:
            conn.execute("BEGIN")
            return service.review_context(conn, pid)

    reference = [comp.lexicon.normalize("標記 " + str(i)) for i in range(33000)]
    barrier = Barrier(8)

    def work(i):
        barrier.wait()
        profile, release = read()
        lex = load_v4_public_lexicon(comp.lexicon.bundle_dir)
        index = _get_release_target_index(release)
        for n in range(len(reference)):
            j = (n + i * 2000) % len(reference)
            assert lex.normalize("標記 " + str(j)) == reference[j]
            if n % 5000 == 0:
                assert read()[0] is profile and _get_release_target_index(release) is index
                assert load_v4_public_lexicon(comp.lexicon.bundle_dir) is lex
        return id(profile), id(release), id(index), id(lex)

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert len(set(pool.map(work, range(8)))) == 1
    prior = read()[0]
    service.store.update_profile(pid, name="新方案")
    assert read()[0] is not prior and read()[0].profile_name == "新方案"


def test_t4_retired_and_series_guards(tmp_path):
    store, pid, comp, base, _ = setup(tmp_path, guards=True)
    tc = client_for(store)
    for name in ("旧月桂", "古月桂", "前月桂"):
        assert not comp.lexicon.lookup("series", name, brand_concept_id="brand_alpha").matched
        detail = ok(tc.post(API + "/concepts", json=concept(pid, canonicalName=name)), 409)["detail"]
        assert detail["code"] == "retired_concept_resurrection_blocked" and "虚构退役原因" in detail["message"]
    for name in ("星耀正式款", "STARLIGHT"):
        assert (
            ok(tc.post(API + "/concepts", json=concept(pid, canonicalName=name)), 409)["detail"]["code"]
            == "duplicate_concept_exists"
        )
    for name in ("星形标", "星辉", "暂无", "12345", "AB12345"):
        detail = ok(tc.post(API + "/concepts", json=concept(pid, canonicalName=name)), 422)["detail"]
        assert detail["blockedItems"][0]["code"] == "r65_non_series_blocked"
    with closing(store._connect()) as db, db:
        db.execute("UPDATE pi_v4_review_candidate SET raw_surface='星形标',normalized_surface='星形标' WHERE id='c1'")
    data = concept(pid, **batch(pid, ids=["c0", "c1"]))
    detail = ok(tc.post(API + "/concepts", json=data), 422)["detail"]
    assert detail["blockedItems"][0]["candidateId"] == "c1" and detail["blockedCount"] == 1
    assert store.get_review_candidate("c0")["rowVersion"] == 1
    assert ok(tc.post(API + "/concepts", json=concept(pid, canonicalName="Moonbeam")))["revision"] == 1


def test_t4_protected_token_rule_and_batch_atomicity(tmp_path):
    store, pid, comp, _, _ = setup(tmp_path, multi=True)
    tc = client_for(store)
    with closing(store._connect()) as db, db:
        db.execute(
            "UPDATE pi_v4_review_candidate SET raw_surface='316L月桂',normalized_surface='316l月桂' WHERE id='c1'"
        )
    data = concept(pid, **batch(pid, ids=["c0", "c1"]), attrCode="material")
    detail = ok(tc.post(API + "/concepts", json=data), 422)["detail"]
    assert detail["blockedCount"] == 1
    blocked = detail["blockedItems"][0]
    assert blocked["candidateId"] == "c1" and blocked["code"] == "protected_feature_blocked"
    assert blocked["meta"]["missingTokens"] == ["316l"]
    with closing(store._connect()) as db:
        assert db.execute("SELECT count(*) FROM pi_v4_profile_concepts").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM pi_jobs WHERE rule_id='dec'").fetchone()[0] == 0
    assert all(store.get_review_candidate(cid)["rowVersion"] == 1 for cid in ("c0", "c1"))
    created = ok(tc.post(API + "/concepts", json=concept(pid, attrCode="material")))
    ok(execute(tc, pid, preview(tc, pid)))
    doc = store.get_v4_release("v2")["snapshot"]
    assert doc["profileConcepts"][0]["provenance"] == "review_ui:" + created["jobId"]
    # An externally assembled rule must still pass the per-atom grouping guard.
    rule = next(r for r in doc["approvedRules"] if r["ruleId"] == "rule_c0")
    rule.update(surface="316L月桂", normalizedSurface="316l月桂")
    rel = compile_m2_release(doc, profile=comp)
    for oov in (False, True):
        slot = dict(status="ok", code="material", sourceField="title", value=[] if oov else ["316L月桂"])
        evidence = [dict(attrCode="material", rawValue="316L月桂", sourceField="title")] if oov else []
        res = rr.apply_v4_m2_grouping(
            compiled=comp,
            m2_release=rel,
            field_texts={"title": "316L月桂"},
            item_result=dict(
                category="箱包", status="ok", attributes=dict(brand=BRAND, material=slot), oovEvidences=evidence
            ),
        )
        assert res["attributes"]["material"] == slot
        assert res["groups"].get("material") == (None if oov else [None])


def test_t1_batch_limit_conflict_and_human_override(tmp_path):
    store, pid, *_ = setup(tmp_path)
    tc = client_for(store)
    rr.submit_review_decisions(
        store, profile_id=pid, operator="alice", action="approve", idempotency_key="ai-1", candidate_ids=["c0"]
    )
    ids = [f"new{i:04}" for i in range(499)] + ["c0"]
    with closing(store._connect()) as db, db:
        db.executemany(
            """INSERT INTO pi_v4_review_candidate
        (id,profile_id,batch_id,attr_code,normalized_surface,raw_surface,created_at,updated_at)
        VALUES(?,?,'bulk','series',?,?,'a','a')""",
            [(x, pid, x, x) for x in ids[:-1]],
        )
    data = dict(**batch(pid, ids), action="reject", reason="  人工改判  ")
    ok(tc.post(API + "/decisions", json=dict(data, candidateIds=ids + ["c1"])), 422)
    ok(tc.post(API + "/decisions", json=data), 409)
    assert store.get_review_candidate(ids[0])["reviewStatus"] == "pending"
    data["expectedRowVersions"]["c0"] = 2
    res = ok(tc.post(API + "/decisions", json=data))
    transitions = store.get_job(res["jobId"])["jobParams"]["candidateTransitions"]
    assert res["updatedCount"] == len(transitions) == 500
    assert transitions[0]["beforeDecision"]["spotCheckStatus"] == "pending_spot_check"
    after = transitions[0]["afterDecision"]
    assert after["spotCheckStatus"] == "not_required" and after["reviewStatus"] == "rejected"
    assert after["decisionOperatorType"] == "human" and after["decisionReason"] == data["reason"]


def test_t1_invalid_classification_and_csrf_legacy_writes(tmp_path):
    store, pid, *_ = setup(tmp_path)
    tc = TestClient(_make_test_app(store))
    for method, url in (("POST", "/profiles"), ("PUT", "/settings"), ("DELETE", "/profiles/" + pid)):
        assert ok(tc.request(method, ROOT + url, json={}), 403)["detail"]["code"] == "csrf_token_invalid"
    for bad in (
        "{}",
        "bad",
        "null",
        '{"agreedAction":"invalid"}',
        '{"agreedAction":"approve_alias","reasons":[1]}',
        '{"agreedAction":"approve_alias","reasons":["same_brand_multi_target:x"]}',
    ):
        with closing(store._connect()) as db, db:
            db.execute("UPDATE pi_v4_review_candidate SET vote_detail_json=? WHERE id='c0'", (bad,))
        with pytest.raises(rr.ReviewForbiddenError):
            rr.submit_review_decisions(
                store, profile_id=pid, operator="alice", action="approve", idempotency_key="ai", candidate_ids=["c0"]
            )
    assert store.get_review_candidate("c0")["rowVersion"] == 1


def test_t5_preview_bound_to_mode_target_subset_and_auto_id(tmp_path):
    store, pid, *_ = setup(tmp_path, 8)
    tc = client_for(store)
    ok(tc.post(API + "/concepts", json=concept(pid)))
    p = preview(tc, pid, target=None)
    assert p["toReleaseId"] and p["rulesDiff"] == dict(added=2, modified=0, removed=0)
    payload = dict(
        profileId=pid,
        baseReleaseId="base",
        releaseId=p["toReleaseId"],
        previewFingerprint=p["previewFingerprint"],
        idempotencyKey="exec",
        asyncExecution=False,
    )
    for overrides in (dict(candidateIds=["c0"]), dict(releaseId="different")):
        assert ok(tc.post(API + "/releases", json=dict(payload, **overrides)), 409)["detail"]["code"] == "preview_stale"
    rollback = {k: v for k, v in payload.items() if k != "releaseId"}
    assert ok(tc.post(API + "/releases/base/rollback", json=rollback), 409)["detail"]["code"] == "preview_stale"
    assert not store.get_profile_maintenance_state(pid)["maintenanceJobId"]
    assert not store.get_v4_release(p["toReleaseId"])
    assert ok(tc.post(API + "/releases", json=payload))["equivalenceCheck"]["equivalent"]
    assert ok(tc.post(API + "/releases", json=payload))["idempotentReplay"]
    assert (
        ok(tc.post(API + "/releases", json=dict(payload, reason="new")), 409)["detail"]["code"]
        == "idempotency_conflict"
    )


def test_t5_legacy_migration_backfill_and_repeat(tmp_path):
    store, pid, *_ = setup(tmp_path)
    with closing(store._connect()) as db, db:
        db.execute(
            "UPDATE pi_v4_review_candidate SET review_status='approved',decision_operator='offline' WHERE id='c0'"
        )
        for suffix in ("sec_cnt", "sec_attr_brand", "batch_sec", "unpub_approved", "spot_check"):
            db.execute("DROP INDEX idx_pi_v4_cand_" + suffix)
        for col in (
            "queue_section",
            "sample_count",
            "row_version",
            "decision_operator_type",
            "spot_check_status",
            "spot_checked_by",
            "spot_checked_at",
        ):
            db.execute("ALTER TABLE pi_v4_review_candidate DROP COLUMN " + col)
        db.commit()
        store._migrate_schema_conn(db)
        db.commit()
        row = store.get_review_candidate("c0")
        assert row["spotCheckStatus"] == "pending_spot_check" and row["decisionOperatorType"] == "ai"
        assert row["queueSection"] == "agree_approve" and row["sampleCount"] == 1 and row["rowVersion"] == 1
        assert store.get_review_candidate("c2")["queueSection"] == "cross_brand_or_multi"
        assert store.get_review_candidate("c4")["queueSection"] == "agree_reject"
        store._migrate_schema_conn(db)
        db.commit()
        assert store.get_review_candidate("c0") == row


def test_t4_canonical_key_merges_and_staged_assignment(tmp_path):
    store, pid, *_ = setup(tmp_path, 3)
    tc = client_for(store)
    created = ok(tc.post(API + "/concepts", json=concept(pid, canonicalName="月桂别名")))
    cid = created["conceptId"]
    q = dict(profileId=pid, attrCode="series", brandScope="brand_alpha", q="月桂")
    assert ok(tc.get(API + "/concepts", params=q))["concepts"][0]["source"] == "profile_staged"
    ok(
        tc.post(
            API + "/decisions", json=dict(**batch(pid, ids=["c1"], key="assign"), action="assign", targetConceptId=cid)
        )
    )
    p = preview(tc, pid)
    assert p["profileConceptsDiff"]["added"][0]["extraMatchedByCanonicalRuleCount"] == 0
    assert ok(execute(tc, pid, p))["equivalenceCheck"]["equivalent"]
    rules = store.get_v4_release("v2")["snapshot"]["approvedRules"]
    assert len(rules) == 2
    canonical = next(r for r in rules if r["surface"] == "月桂别名")
    assert canonical["ruleKind"] == "official" and canonical["provenance"] == "review_candidate:c0"
    assert ok(tc.get(API + "/concepts", params=q))["concepts"][0]["source"] == "profile_active"
    assert not ok(tc.get(API + "/concepts", params=dict(q, includeProfileConcepts=False)))["concepts"]
