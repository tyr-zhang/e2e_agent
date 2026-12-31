"""Unit tests for the pure deterministic core."""

from __future__ import annotations

from webprobe.explore.fingerprint import (
    fingerprint,
    skeleton_from_a11y,
    templatize,
)


class TestTemplatize:
    def test_numeric_id_becomes_placeholder(self):
        assert templatize("http://x.com/orders/9876543", "http://x.com") == "/orders/:id"

    def test_hash_id_becomes_placeholder(self):
        assert templatize("http://x.com/orders/A1b2-3c4d5e6f7g", "http://x.com") == "/orders/:id"

    def test_uuid_becomes_placeholder(self):
        assert templatize("http://x.com/items/550e8400-e29b-41d4-a716-446655440000",
                          "http://x.com") == "/items/:id"

    def test_stable_path_untouched(self):
        assert templatize("http://x.com/checkout", "http://x.com") == "/checkout"

    def test_query_dropped_by_default(self):
        assert templatize("http://x.com/list?page=3&tab=all", "http://x.com") == "/list"

    def test_kept_query_params_survive_sorted(self):
        assert templatize("http://x.com/list?b=2&a=1", "http://x.com", ["a", "b"]) == "/list?a=1&b=2"

    def test_fragment_dropped(self):
        assert templatize("http://x.com/list#anchor", "http://x.com") == "/list"


def _tree(children):
    return {"role": "root", "children": children}


def _node(role, name=None, children=None, level=None):
    node = {"role": role, "name": name, "children": children or []}
    if level is not None:
        node["level"] = level
    return node


class TestSkeleton:
    def test_text_values_are_stripped(self):
        skel = skeleton_from_a11y(_tree([_node("heading", "订单列表")]))
        assert skel == [{"role": "heading", "children": [], "landmark": None}][:0] or \
            "landmark" not in skel[0]
        assert "订单列表" not in str(skel)

    def test_repeated_siblings_collapse(self):
        skel = skeleton_from_a11y(_tree([_node("list", children=[_node("listitem", "ORD-1"),
                                                                 _node("listitem", "ORD-2"),
                                                                 _node("listitem", "ORD-3")])]))
        # all three listitems collapse to one ("listitem", "N") marker
        flat = str(skel)
        assert "ORD-1" not in flat
        assert "('listitem', 'N')" in flat

    def test_12_rows_and_37_rows_share_fingerprint(self):
        t = "/orders/:id"
        fp1 = fingerprint(t, skeleton_from_a11y(
            _tree([_node("table", children=[_node("row", "r")] * 12)])))
        fp2 = fingerprint(t, skeleton_from_a11y(
            _tree([_node("table", children=[_node("row", "r")] * 37)])))
        assert fp1 == fp2

    def test_different_button_sets_are_distinct(self):
        """已支付/待支付订单详情页因按钮集合不同而是两个节点 (§3.2)."""
        unpaid = fingerprint("/orders/:id", skeleton_from_a11y(
            _tree([_node("button", "确认支付")])))
        paid = fingerprint("/orders/:id", skeleton_from_a11y(
            _tree([_node("text", "已支付")])))
        assert unpaid != paid

    def test_generic_roles_stripped(self):
        skel = skeleton_from_a11y(_tree([_node("generic", children=[_node("button", "提交")])]))
        flat = str(skel)
        assert "generic" not in flat and "button" in flat

    def test_level_preserved_for_headings(self):
        skel = skeleton_from_a11y(_tree([_node("heading", "标题", level=1)]))
        assert skel[0]["children"][0].get("level") == 1
