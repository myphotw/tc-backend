from importlib import import_module


seed = import_module("migrations.versions.20261217_0026_bookmanager_catalog_seed")


def test_kdc_snapshot_contains_only_published_codes_with_all_ancestors():
    rows = seed._load_kdc()
    by_code = {row["code"]: row for row in rows}
    assert len(rows) == len(by_code) == 887
    assert sum(row["parent_code"] is None for row in rows) == 10
    assert sum(code.endswith("0") and not code.endswith("00") for code in by_code) == 87
    assert sum(not code.endswith("0") for code in by_code) == 790
    assert by_code["001"]["parent_code"] == "000"
    assert by_code["813"]["parent_code"] == "810"
    assert by_code["810"]["parent_code"] == "800"
    assert by_code["800"]["parent_code"] is None
    assert by_code["810"]["name"] == "한국문학"
    assert by_code["820"]["name"] == "중국문학"
    assert by_code["910"]["name"] == "아시아"
    assert not {"002", "260", "610", "970"} & by_code.keys()
    for row in rows:
        if row["parent_code"] is not None:
            assert row["parent_code"] in by_code
            assert row["parent_code"] < row["code"]


def test_country_defaults_are_unique_and_complete():
    assert len(seed._COUNTRIES) == 16
    assert set(seed._COUNTRIES) == {
        "대한민국", "일본", "중국", "대만", "미국", "영국", "프랑스", "독일",
        "러시아", "이탈리아", "스페인", "캐나다", "호주", "인도", "스웨덴", "네덜란드",
    }
    assert len({name.casefold() for name in seed._COUNTRIES}) == 16
