"""main.py 纯函数单元测试(不发网络请求、不启动浏览器)。

运行:pytest  (依赖见 requirements-dev.txt)
"""

from __future__ import annotations

import json

import pytest

from main import (
    MANIFEST_NAME,
    Post,
    assign_dirnames,
    build_img_url,
    dedupe_posts,
    extract_img_paths,
    image_extension,
    is_entry_complete,
    is_retryable_status,
    jittered_backoff,
    load_manifest,
    manifest_path,
    parse_favorites_posts,
    parse_imgs_json,
    parse_max_page,
    sanitize_dirname,
    save_manifest,
    short_hash,
    truncate,
)

# --------------------------------------------------------------------------- #
# 夹具:取自线上真实页面结构(作品页 imgs_json)与符合选择器语义的收藏列表片段
# --------------------------------------------------------------------------- #

REAL_WORK_HTML = """<html><body>
<div class="header">...</div>
<div id="imgs_json" style="display:none">[{"img":"2610/30/03a6869e56ab30bbb9ad0aa2f62ea49d.jpg","width":1024,"height":683,"content":"","text":""},{"img":"2610-30-98aea90f059a3f04837f26b59e33efba.png","width":800,"height":533}]</div>
<div class="article-body">正文</div>
</body></html>"""

FAVORITES_HTML = """<html><body>
<ul class="pagination">
  <li><a href="/users/favorites?page=1">1</a></li>
  <li><a href="/users/favorites?page=2">2</a></li>
  <li><a href="/users/favorites?page=5">5</a></li>
</ul>
<div class="work-list">
  <div class="work-thumbnail">
    <a class="thumbnail" href="/works/123456"><img src="c.jpg"><span class="title">作品甲</span></a>
  </div>
  <div class="work-thumbnail">
    <a class="thumbnail" href="#"><span class="title">占位项</span></a>
  </div>
  <a class="banner" href="/works/999999"><span class="title">广告位</span></a>
  <div class="work-thumbnail">
    <a href="/works/789" class="thumbnail wide"><p class="subtitle">副标题不算</p><div class="title">作品乙</div></a>
  </div>
  <div class="work-thumbnail">
    <a class="thumbnail" href="/works/321"><span class="title">   </span></a>
  </div>
</div>
</body></html>"""


# --------------------------------------------------------------------------- #
# 目录名与 URL 工具
# --------------------------------------------------------------------------- #

class TestSanitizeDirname:
    def test_illegal_chars_replaced(self):
        assert sanitize_dirname('a/b:c*d?"e<f>g|h') == "a_b_c_d__e_f_g_h"

    def test_truncated_to_max_length(self):
        result = sanitize_dirname("长" * 200)
        assert len(result) <= 80

    def test_trailing_dot_and_space_stripped(self):
        assert sanitize_dirname("作品 ... ") == "作品"

    def test_empty_falls_back_to_untitled(self):
        assert sanitize_dirname("") == "untitled"
        assert sanitize_dirname("   ") == "untitled"
        assert sanitize_dirname(None) == "untitled"  # type: ignore[arg-type]


class TestBuildImgUrl:
    def test_strips_leading_slash_and_appends_style(self):
        url = build_img_url("/2610/30/abc.jpg")
        assert url == "http://imgoss.cnu.cc/2610/30/abc.jpg?x-oss-process=style/content"

    def test_relative_path_untouched(self):
        assert build_img_url("2610/a.png").startswith("http://imgoss.cnu.cc/2610/a.png?")


class TestImageExtension:
    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("2610/30/abc.jpg", ".jpg"),
            ("2610/30/abc.PNG", ".png"),           # 大小写归一
            ("a/b.mp4?x-oss-process=style/x", ".mp4"),  # 忽略查询参数
            ("no_extension", ".jpg"),               # 未知回退 .jpg
            ("file.toolongext", ".jpg"),            # 超长伪扩展名回退
        ],
    )
    def test_extensions(self, path, expected):
        assert image_extension(path) == expected


class TestTruncate:
    def test_short_unchanged(self):
        assert truncate("短标题", 24) == "短标题"

    def test_long_gets_ellipsis(self):
        result = truncate("x" * 40, width=10)
        assert result == "x" * 9 + "…"
        assert len(result) == 10


class TestShortHash:
    def test_deterministic_and_hex6(self):
        assert short_hash("http://a/b") == short_hash("http://a/b")
        assert len(short_hash("http://a/b")) == 6
        int(short_hash("http://a/b"), 16)  # 合法十六进制

    def test_different_inputs_differ(self):
        assert short_hash("url-1") != short_hash("url-2")


class TestBackoffAndRetry:
    @pytest.mark.parametrize("status,expected", [
        (429, True), (500, True), (502, True), (503, True),
        (400, False), (403, False), (404, False), (410, False), (200, False),
    ])
    def test_is_retryable_status(self, status, expected):
        assert is_retryable_status(status) is expected

    def test_jittered_backoff_bounds(self):
        for _ in range(50):
            v1 = jittered_backoff(1)
            assert 0.5 <= v1 <= 1.5          # min(2^0, cap)=1 ± 抖动
            v_big = jittered_backoff(10, cap=8.0)
            assert 4.0 <= v_big <= 12.0      # cap=8 ± 50% 抖动


class TestPostWorkId:
    def test_extracts_numeric_id(self):
        assert Post("t", "http://www.cnu.cc/works/684526").work_id == "684526"

    def test_no_match_returns_empty(self):
        assert Post("t", "http://www.cnu.cc/users/me").work_id == ""


# --------------------------------------------------------------------------- #
# HTML 解析
# --------------------------------------------------------------------------- #

class TestImgsJsonParsing:
    def test_parses_real_work_page(self):
        raw = parse_imgs_json(REAL_WORK_HTML)
        assert raw is not None and raw.startswith("[{")
        paths = extract_img_paths(raw)
        assert paths == [
            "2610/30/03a6869e56ab30bbb9ad0aa2f62ea49d.jpg",
            "2610-30-98aea90f059a3f04837f26b59e33efba.png",
        ]

    def test_single_quoted_attr(self):
        html = "<div id='imgs_json' class='hide'>[]</div>"
        assert parse_imgs_json(html) == "[]"

    def test_missing_node_returns_none(self):
        assert parse_imgs_json("<html><body>无数据</body></html>") is None

    @pytest.mark.parametrize("raw,expected", [
        (None, None),                 # 节点缺失 → 抓取失败
        ("{broken json", None),       # 非法 JSON → 抓取失败
        ('{"img": "x"}', None),       # 非列表结构 → 抓取失败
        ("[]", []),                   # 合法但无图 → 空列表(记为完成)
    ])
    def test_extract_img_paths_edge_cases(self, raw, expected):
        assert extract_img_paths(raw) == expected

    def test_entries_without_img_filtered(self):
        raw = json.dumps([{"img": "a.jpg"}, {"w": 1}, "junk", None])
        assert extract_img_paths(raw) == ["a.jpg"]


class TestFavoritesParsing:
    def test_extracts_only_thumbnail_works(self):
        posts = parse_favorites_posts(FAVORITES_HTML)
        # href="#" 占位与非 thumbnail 的横幅链接都应被排除
        assert [p.url for p in posts] == [
            "http://www.cnu.cc/works/123456",
            "http://www.cnu.cc/works/789",
            "http://www.cnu.cc/works/321",
        ]

    def test_title_extraction_and_fallback(self):
        posts = parse_favorites_posts(FAVORITES_HTML)
        assert posts[0].title == "作品甲"
        assert posts[1].title == "作品乙"      # class 顺序不同 + title 为 div
        assert posts[2].title == "(无标题)"    # 空白标题回退

    def test_empty_page(self):
        assert parse_favorites_posts("<html></html>") == []


class TestParseMaxPage:
    def test_takes_max_from_pagination(self):
        assert parse_max_page(FAVORITES_HTML) == 5

    def test_no_pagination_returns_1(self):
        assert parse_max_page("<html><body>没有分页</body></html>") == 1


class TestDedupePosts:
    def test_keeps_order_and_removes_duplicates(self):
        a = Post("甲", "http://x/works/1")
        b = Post("乙", "http://x/works/2")
        assert dedupe_posts([a, b, a]) == [a, b]


# --------------------------------------------------------------------------- #
# 目录分配(碰撞修复)
# --------------------------------------------------------------------------- #

class TestAssignDirnames:
    def test_unique_titles_keep_plain_names(self):
        posts = [Post("作品甲", "http://x/works/1"), Post("作品乙", "http://x/works/2")]
        result = assign_dirnames(posts, {})
        assert result == {p.url: p.title for p in posts}

    def test_duplicate_titles_get_id_suffix(self):
        posts = [
            Post("同名作品", "http://x/works/111"),
            Post("同名作品", "http://x/works/222"),
        ]
        result = assign_dirnames(posts, {})
        assert result[posts[0].url] == "同名作品"
        assert result[posts[1].url] == "同名作品_222"

    def test_manifest_stored_dir_preserved_after_title_change(self):
        url = "http://x/works/333"
        manifest = {url: {"title": "旧标题", "dir": "旧标题"}}
        result = assign_dirnames([Post("新标题", url)], manifest)
        assert result[url] == "旧标题"

    def test_collision_with_unfavorited_old_work_gets_suffix(self):
        # 同名目录已被另一个(已取消收藏的)作品占用 → 新作品必须换名
        old = {"dir": "同名作品"}
        posts = [Post("同名作品", "http://x/works/444")]
        result = assign_dirnames(posts, {"http://x/gone": old})
        assert result[posts[0].url] == "同名作品_444"

    def test_no_work_id_falls_back_to_hash_suffix(self):
        posts = [
            Post("无ID作品", "http://x/user/abc"),
            Post("无ID作品", "http://x/user/def"),
        ]
        result = assign_dirnames(posts, {})
        assert result[posts[0].url] == "无ID作品"
        second = result[posts[1].url]
        assert second.startswith("无ID作品_") and len(second) > len("无ID作品_")


# --------------------------------------------------------------------------- #
# manifest 读写
# --------------------------------------------------------------------------- #

class TestManifest:
    def test_load_missing_file_returns_empty(self, tmp_path):
        data = load_manifest(tmp_path / MANIFEST_NAME)
        assert data == {"version": 1, "posts": {}}

    def test_save_load_roundtrip(self, tmp_path):
        path = manifest_path(tmp_path)
        payload = {
            "version": 1,
            "posts": {"http://x/works/1": {"title": "甲", "dir": "甲",
                                           "files": ["1.jpg"], "status": "done"}},
        }
        save_manifest(path, payload)
        assert load_manifest(path) == payload

    def test_corrupt_file_backed_up_and_reset(self, tmp_path):
        path = manifest_path(tmp_path)
        path.write_text("{corrupt!!", encoding="utf-8")
        data = load_manifest(path)
        assert data["posts"] == {}
        backup = path.with_name(path.name + ".corrupt")
        assert backup.exists() and not path.exists()

    def test_wrong_schema_treated_as_corrupt(self, tmp_path):
        path = manifest_path(tmp_path)
        path.write_text(json.dumps({"version": 1, "posts": ["not", "a", "dict"]}),
                        encoding="utf-8")
        assert load_manifest(path)["posts"] == {}


class TestEntryComplete:
    def _make_entry(self, tmp_path, files=("1.jpg",)):
        work_dir = tmp_path / "作品"
        work_dir.mkdir()
        for name in files:
            (work_dir / name).write_bytes(b"x")
        return {"dir": "作品", "files": list(files), "status": "done"}

    def test_all_present(self, tmp_path):
        assert is_entry_complete(self._make_entry(tmp_path), tmp_path) is True

    def test_missing_file(self, tmp_path):
        entry = self._make_entry(tmp_path, files=("1.jpg", "2.jpg"))
        (tmp_path / "作品" / "2.jpg").unlink()
        assert is_entry_complete(entry, tmp_path) is False

    def test_empty_file_counts_as_missing(self, tmp_path):
        work_dir = tmp_path / "作品"
        work_dir.mkdir()
        (work_dir / "1.jpg").write_bytes(b"")
        entry = {"dir": "作品", "files": ["1.jpg"], "status": "done"}
        assert is_entry_complete(entry, tmp_path) is False

    def test_status_not_done(self, tmp_path):
        entry = self._make_entry(tmp_path)
        entry["status"] = "failed"
        assert is_entry_complete(entry, tmp_path) is False

    @pytest.mark.parametrize("entry", [None, "junk", {}, {"dir": "作品"}, 42])
    def test_malformed_entries(self, tmp_path, entry):
        assert is_entry_complete(entry, tmp_path) is False
