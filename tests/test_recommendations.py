from uuid import UUID

import httpx
import pytest
from fastmcp import Client

from arr_assistant_mcp import main, recommendations
from arr_assistant_mcp.client import ArrError

VIEWER = UUID(int=135).hex


def row(n, *, kind="Movie", genres=("Adventure",), rating=7, **extra):
    return {
        "Id": UUID(int=n).hex,
        "Type": kind,
        "Name": f"Title {n}",
        "ProviderIds": {"Tmdb": str(n), "Tvdb": str(n + 100)},
        "Genres": list(genres),
        "CommunityRating": rating,
        "RunTimeTicks": 90 * 600_000_000,
        "UserData": {"Played": False, "PlayCount": 0, "UserId": "hidden"},
        "Path": "/hidden",
        **extra,
    }


@pytest.fixture
def jelly(arr, monkeypatch):
    settings = arr.config
    settings.jellyfin_url = "https://media.test/jellyfin"
    settings.jellyfin_api_key = "sensitive-jellyfin-key"
    settings.jellyfin_user_id = VIEWER
    replies = []
    calls = []

    async def handle(_self, request: httpx.Request):
        assert request.method == "GET" and request.url.path == "/jellyfin/Items"
        assert (
            "X-Api-Key" not in request.headers
            and "sensitive-jellyfin-key" in request.headers["Authorization"]
        )
        params = dict(request.url.params)
        assert params["userId"] == VIEWER and "sensitive-" not in str(request.url)
        assert params["fields"] == "ProviderIds,Genres" and params["enableImages"] == "false"
        calls.append(params)
        reply = replies.pop(0)
        if isinstance(reply, list):
            reply = {"Items": reply, "TotalRecordCount": len(reply)}
        return httpx.Response(200, json=reply)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", handle)
    return replies, calls


async def test_recommendation_genres_runtime_dedup_and_explanations(jelly):
    replies, calls = jelly
    replies.extend(
        [
            [row(1, genres=("Drama", "Adventure"))],
            [
                row(1),
                row(2, genres=("Mystery",), rating=10),
                row(3, genres=("Mystery", "Adventure"), rating=7),
                row(4, genres=("Mystery", "Adventure"), rating=9, ProviderIds={"Tmdb": "3"}),
                row(
                    5, genres=("Mystery", "Adventure"), rating=10, RunTimeTicks=90 * 600_000_000 + 1
                ),
                row(6, genres=("Mystery", "Adventure"), rating=10, RunTimeTicks=None),
                row(7, genres=("Mystery",), IsPlaceHolder=True),
                row(8, genres=("Adventure",), rating=10),
                row(9, genres=("Mystery",), rating=10, ProviderIds={"Tmdb": "1"}),
                row(10, kind="Series", genres=("Mystery", "Adventure"), rating=0),
            ],
        ]
    )
    async with Client(main.mcp) as client:
        result = (
            await client.call_tool(
                "recommend_media",
                {
                    "like_item_id": str(UUID(int=1)),
                    "genres": ["mystery", "Mystery "],
                    "media_type": "movie",
                    "max_minutes": 90,
                },
            )
        ).structured_content
    assert [p["item"]["title"] for p in result["picks"]] == ["Title 4", "Title 2"]
    first = result["picks"][0]
    assert first["minutes"] == 90 and first["matching_genres"] == ["Adventure", "Mystery"]
    assert first["why"] == "Matches Adventure, Mystery. Shares 1 genre with Title 1."
    assert result["scanned"] == 10 and not result["truncated"] and "hidden" not in str(result)
    assert calls[0]["ids"] == UUID(int=1).hex and calls[1]["genres"] == "Mystery"
    assert all(c["enableUserData"] == "false" and "isPlayed" not in c for c in calls)


async def test_unplayed_requires_both_server_filter_and_viewer_evidence(jelly):
    replies, calls = jelly
    replies.append(
        [
            row(1, UserData={"Played": True}),
            row(2, UserData={}),
            row(3, UserData=None),
            row(4, UserData={"Played": 0}),
            row(5),
        ]
    )
    report = await main.recommend_media(["Adventure", "Drama"], unplayed_only=True)
    assert [p.item.title for p in report.picks] == ["Title 5"]
    assert calls[0]["genres"] == "Adventure|Drama" and calls[0]["isPlayed"] == "false"
    assert calls[0]["enableUserData"] == "true"
    assert "UserData" not in report.model_dump_json()


async def test_recommendations_require_configuration(arr):
    with pytest.raises(ValueError, match="JELLYFIN_USER_ID"):
        await main.recommend_media(["Animation"], unplayed_only=True)
    with pytest.raises(ArrError, match="JELLYFIN_URL"):
        await main.recommend_media(["Animation"])


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"like_item_id": "bad"},
        {"like_item_id": "0" * 32},
        {"genres": [" "]},
        {"genres": ["A|B"]},
        {"genres": ["Drama"] * 9},
        {"genres": ["X"], "limit": 21},
        {"genres": ["A"], "unplayed_only": 1},
        {"genres": ["X"], "max_minutes": 0},
    ],
)
async def test_invalid_inputs_make_no_requests(jelly, args):
    async with Client(main.mcp) as client:
        assert (await client.call_tool("recommend_media", args, raise_on_error=False)).is_error
    assert not jelly[1]


@pytest.mark.parametrize(
    "items",
    [
        [],
        [row(1), row(2)],
        [row(2)],
        [row(1, kind="Episode")],
        [row(1, IsMissing=True)],
        [row(1, genres=())],
    ],
)
async def test_unusable_seed_never_looks_up_another_scope(jelly, items):
    replies, calls = jelly
    replies.append(items)
    with pytest.raises((ArrError, ValueError)):
        await main.recommend_media(like_item_id=UUID(int=1).hex)
    assert len(calls) == 1 and calls[0]["userId"] == VIEWER


async def test_seed_only_bounded_paging_and_rating_tie_break(jelly, monkeypatch):
    replies, calls = jelly
    monkeypatch.setattr(recommendations, "PAGE_SIZE", 2)
    monkeypatch.setattr(recommendations, "MAX_PAGES", 2)
    replies.extend(
        [
            [row(1, genres=("Adventure", "Sci-Fi"))],
            {
                "Items": [row(4, kind="Series", rating=True), row(3, kind="Series", rating=5)],
                "TotalRecordCount": 7,
            },
            {
                "Items": [row(2, kind="Series", rating=5), row(5, kind="Series", rating=11)],
                "TotalRecordCount": 7,
                "StartIndex": 2,
            },
        ]
    )
    report = await main.recommend_media(like_item_id=UUID(int=1).hex, media_type="series")
    assert report.scanned == 4 and report.truncated
    assert [p.item.title for p in report.picks] == ["Title 2", "Title 3", "Title 4", "Title 5"]
    assert report.picks[-1].community_rating is None
    assert calls[1]["genres"] == "Adventure|Sci-Fi"
    assert [p["startIndex"] for p in calls[1:]] == ["0", "2"]


async def test_partial_duplicate_and_invalid_pages_are_visible(jelly):
    replies, _ = jelly
    replies.extend(
        [
            {"Items": [row(1), row(1)], "TotalRecordCount": 5},
            {"Items": [row(1)], "TotalRecordCount": 0},
            [row(1, Genres={1: 1})],
        ]
    )
    report = await main.recommend_media(["Adventure"])
    assert report.truncated and report.scanned == 1 and len(report.picks) == 1
    with pytest.raises(ArrError, match="pagination"):
        await main.recommend_media(["Adventure"])
    with pytest.raises(ArrError, match="genre"):
        await main.recommend_media(["Adventure"])
