"""监测目标去重：同一群 + 同一平台 + 同一 ID 只能有一行

用户问「pixiv 订阅如果发生重复会怎么样」——答案在库层面：
``UNIQUE(group_id, platform, target_id)`` 把重复 add 变成一次 UPDATE，
所以不会有第二行、也不会重复推送。

这里同时锁死一个真实缺陷：``ON CONFLICT DO UPDATE`` **不会**更新
``last_insert_rowid()``，早先 ``add_target`` 直接返回 ``cur.lastrowid``，
拿到的是本连接上一次插入的 rowid —— 跟着去 ``update_target_name()``
会把别的目标的名字改掉。
"""

from plugins.monitor.database import (
    add_target,
    find_target,
    get_target,
    init_db,
    list_targets,
    remove_target,
    update_target_name,
)

GROUP = 999002


def _enabled_targets(group_id: int = GROUP) -> list[dict]:
    return list_targets(group_id)


class TestAddTargetReturnsOwnId:
    def test_add_twice_creates_one_row(self):
        init_db()
        first = add_target(GROUP, "pixiv_illust", "38297201", "画师A")
        second = add_target(GROUP, "pixiv_illust", "38297201", "画师A")

        assert first > 0
        assert second == first
        assert len(_enabled_targets()) == 1

    def test_returns_own_id_not_last_insert_id(self):
        """A、B 各插一行后再 add A，必须返回 A 的 id（不是 B 的）"""
        init_db()
        a = add_target(GROUP, "bilibili_live", "111")
        b = add_target(GROUP, "bilibili_live", "222")
        again = add_target(GROUP, "bilibili_live", "111", "新名字")

        assert again == a
        assert b != a

        update_target_name(again, "改过的名字")
        assert get_target(a)["target_name"] == "改过的名字"
        assert get_target(b)["target_name"] == "", "不能把 B 的显示名改掉"

    def test_same_target_in_two_groups_is_two_rows(self):
        """跨群是有意的独立订阅，唯一键含 group_id"""
        init_db()
        one = add_target(GROUP, "pixiv_illust", "38297201")
        other = add_target(GROUP + 1, "pixiv_illust", "38297201")

        assert one != other
        assert find_target(GROUP, "pixiv_illust", "38297201") is not None
        assert find_target(GROUP + 1, "pixiv_illust", "38297201") is not None


class TestFindTarget:
    def test_missing_returns_none(self):
        init_db()
        assert find_target(GROUP, "pixiv_illust", "404") is None

    def test_finds_soft_deleted_row(self):
        init_db()
        rid = add_target(GROUP, "pixiv_illust", "555", "旧名字")
        assert remove_target(rid) is True

        row = find_target(GROUP, "pixiv_illust", "555")
        assert row is not None, "find_target 必须能看见软删除的行，否则 add 会误判成新目标"
        assert row["enabled"] == 0
        assert row["id"] == rid


class TestReaddAfterRemove:
    def test_reenables_previous_row(self):
        init_db()
        rid = add_target(GROUP, "pixiv_illust", "666", "老画师")
        remove_target(rid)

        again = add_target(GROUP, "pixiv_illust", "666")

        assert again == rid, "重新订阅要复用旧行，而不是新增一行"
        row = find_target(GROUP, "pixiv_illust", "666")
        assert row["enabled"] == 1
        assert row["target_name"] == "老画师", "空显示名不能把旧名字冲掉"

    def test_empty_name_does_not_wipe_existing(self):
        init_db()
        add_target(GROUP, "bilibili_dynamic", "777", "正经名字")
        add_target(GROUP, "bilibili_dynamic", "777", "")

        assert find_target(GROUP, "bilibili_dynamic", "777")["target_name"] == "正经名字"

    def test_new_name_overwrites(self):
        init_db()
        add_target(GROUP, "bilibili_dynamic", "888", "旧名")
        add_target(GROUP, "bilibili_dynamic", "888", "新名")

        assert find_target(GROUP, "bilibili_dynamic", "888")["target_name"] == "新名"
