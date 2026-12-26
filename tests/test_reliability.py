"""
What hifi-api does when Tidal says no: a cancelled token, a dead account, a
rate limit, a song that cannot be played. Runs against a made-up Tidal, so it
needs neither a network nor an account:

    python -m unittest tests.test_reliability
"""
import asyncio
import json
import logging
import os
import tempfile
import unittest
from unittest import mock

# Set before main is loaded, which reads its accounts on import. An empty value
# also keeps a real one in .env out.
for name in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN", "USER_ID", "CATALOG_TOKEN", "CATALOG_ACCESS_TOKEN", "CATALOG_REFRESH_TOKEN", "CORS_ORIGINS"):
    os.environ[name] = ""
os.environ["USE_PROXIES"] = "False"
os.environ["TOKEN_FILE"] = os.path.join(tempfile.gettempdir(), "hifi-api-no-such-token.json")

import httpx

import main

TRACK = "/v1/tracks/1/playbackinfo"


def account(name):
    return {"client_id": name, "client_secret": "x", "refresh_token": name, "user_id": "1", "access_token": None, "expires_at": 0}


class Tidal:
    """Hands out tokens to accounts that are not `dead`, and answers with `replies` before it says yes."""

    def __init__(self):
        self.dead, self.revoked, self.replies = set(), set(), []
        self.logins, self.asked = [], []

    def __call__(self, request):
        if request.url.host == "auth.tidal.com":
            name = dict(httpx.QueryParams(request.content.decode()))["refresh_token"]
            self.logins.append(name)
            if name in self.dead:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token could not be verified"})
            return httpx.Response(200, json={"access_token": f"{name}-{len(self.logins)}", "expires_in": 3600})
        token = request.headers["authorization"].removeprefix("Bearer ")
        self.asked.append(token)
        if token in self.revoked:
            return httpx.Response(401, json={"status": 401, "subStatus": 11002, "userMessage": "Token could not be verified"})
        reply = self.replies.pop(0) if self.replies else httpx.Response(200, json={"id": 1})
        if isinstance(reply, Exception):
            raise reply
        return reply


class Reliability(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.tidal = Tidal()
        self.slept = []
        main._http_client = httpx.AsyncClient(transport=httpx.MockTransport(self.tidal))
        self.addAsyncCleanup(main._http_client.aclose)
        main._playback_jobs.clear()
        # Off, except in the tests that are about it.
        main._catalog_cache = main.CatalogCache(0)
        self.accounts("a")

        real_sleep = asyncio.sleep

        async def sleep(seconds, *args):
            self.slept.append(seconds)
            await real_sleep(0)

        main.asyncio.sleep = sleep
        self.addCleanup(setattr, main.asyncio, "sleep", real_sleep)

    def accounts(self, *names, catalog=None):
        main._creds[:] = [account(name) for name in names]
        main._catalog_cred = account(catalog) if catalog else None
        main._refresh_locks.clear()
        main._playback_pool = main.PlaybackCredentialPool(main._creds)

    async def get(self, path):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(main.app), base_url="http://hifi") as client:
            return await client.get(path)

    # ── the token ──

    async def test_a_cancelled_token_is_replaced_once_for_everyone(self):
        await self.get("/info/?id=1")
        self.tidal.revoked.add("a-1")
        answers = await asyncio.gather(*(self.get("/info/?id=1") for _ in range(10)))
        self.assertEqual({a.status_code for a in answers}, {200})
        self.assertEqual(self.tidal.logins, ["a", "a"])

    async def test_a_token_that_never_works_is_not_asked_for_forever(self):
        self.tidal.revoked.update(f"a-{n}" for n in range(1, 50))
        self.assertEqual((await self.get("/info/?id=1")).status_code, 401)
        self.assertEqual(len(self.tidal.logins), 2)

    async def test_what_is_missing_does_not_cost_a_login(self):
        self.tidal.replies = [httpx.Response(404, json={"status": 404, "subStatus": 2001, "userMessage": "Track not found"})]
        answer = await self.get("/lyrics/?id=1")
        self.assertEqual((answer.status_code, answer.json()), (404, {"detail": "Track not found", "subStatus": 2001}))
        self.assertEqual((len(self.tidal.logins), len(self.tidal.asked)), (1, 1))

    # ── the accounts ──

    async def test_a_dead_account_is_passed_over(self):
        self.accounts("a", "b")
        self.tidal.dead.add("b")
        for path in ["/info/?id=1", "/track/?id=1"] * 20:
            self.assertEqual((await self.get(path)).status_code, 200)
        # Found out once by a lookup and at most once more by a song, then left alone.
        self.assertLessEqual(self.tidal.logins.count("b"), 2)
        self.assertEqual(main._playback_pool.available, main._playback_pool.size)

    async def test_songs_asked_for_at_once_all_play_on_the_account_that_works(self):
        self.accounts("b", "a")
        self.tidal.dead.add("b")
        answers = await asyncio.gather(*(self.get("/track/?id=1") for _ in range(6)))
        self.assertEqual({a.status_code for a in answers}, {200})
        self.assertEqual((main._playback_pool.size, main._playback_pool.available), (1, 1))

    async def test_a_dead_catalog_account_falls_back_to_the_others(self):
        self.accounts("a", catalog="c")
        self.tidal.dead.add("c")
        for _ in range(5):
            self.assertEqual((await self.get("/info/?id=1")).status_code, 200)
        self.assertEqual(self.tidal.logins.count("c"), 1)

    async def test_the_only_account_says_that_it_is_dead_and_is_tried_again(self):
        self.tidal.dead.add("a")
        for path in ("/info/?id=1", "/track/?id=1"):
            answer = await self.get(path)
            self.assertEqual((answer.status_code, answer.json()["detail"]), (401, "Tidal Auth Error: Token could not be verified"))
        self.tidal.dead.clear()
        for path in ("/info/?id=1", "/track/?id=1"):
            self.assertEqual((await self.get(path)).status_code, 200)

    async def test_a_song_waiting_in_line_moves_on_too(self):
        self.accounts("b", "a")
        self.tidal.dead.add("b")
        held = [main._playback_pool.try_acquire(), main._playback_pool.try_acquire()]
        place = await self.get("/video/?id=1")
        self.assertEqual(place.status_code, 202)
        for cred in held:
            main._playback_pool.release(cred)
        await main._playback_jobs[place.json()["requestId"]].task
        self.assertEqual((await self.get(place.json()["statusUrl"])).json()["video"], {"id": 1})

    # ── patience ──

    async def test_waits_as_long_as_tidal_asks(self):
        self.tidal.replies = [httpx.Response(429, headers={"Retry-After": "8"})]
        self.assertEqual((await self.get("/info/?id=1")).status_code, 200)
        self.assertEqual(self.slept, [8])

    async def test_waits_longer_each_time_when_tidal_does_not_say(self):
        self.tidal.replies = [httpx.Response(429), httpx.Response(429, headers={"Retry-After": "0"}), httpx.Response(429, headers={"Retry-After": "soon"})]
        self.assertEqual((await self.get("/info/?id=1")).status_code, 200)
        self.assertEqual(self.slept, [1, 2, 4])

    async def test_a_long_wait_is_the_clients_to_do(self):
        self.tidal.replies = [httpx.Response(429, headers={"Retry-After": "60"})]
        answer = await self.get("/info/?id=1")
        self.assertEqual((answer.status_code, answer.headers["retry-after"], self.slept), (429, "60", []))

    # ── what went wrong ──

    async def test_a_song_that_is_refused_is_not_a_login_problem(self):
        refusal = {"status": 401, "subStatus": 4005, "userMessage": "Asset is not ready for playback"}
        self.tidal.replies = [httpx.Response(401, json=refusal)]
        answer = await self.get("/track/?id=1")
        self.assertEqual((answer.status_code, answer.json()), (422, {"detail": "Asset is not ready for playback", "subStatus": 4005}))
        self.assertEqual((len(self.tidal.logins), len(self.tidal.asked)), (1, 1))

    async def test_the_reason_survives_the_line(self):
        self.tidal.replies = [httpx.Response(401, json={"subStatus": 4005, "userMessage": "Asset is not ready for playback"})]
        cred = main._playback_pool.try_acquire()
        place = (await self.get("/video/?id=1")).json()
        main._playback_pool.release(cred)
        await main._playback_jobs[place["requestId"]].task
        answer = await self.get(place["statusUrl"])
        self.assertEqual((answer.status_code, answer.json()["detail"], answer.json()["subStatus"]), (422, "Asset is not ready for playback", 4005))

    async def test_other_ways_of_saying_no(self):
        for reply, status, detail in [
            (httpx.Response(404, json={"errors": [{"code": "NOT_FOUND", "detail": "Artist not found"}]}), 404, "Artist not found"),
            (httpx.Response(500, text="<html>"), 500, "Upstream API error"),
            (httpx.Response(400, json=["odd"]), 400, "Upstream API error"),
            (httpx.ReadTimeout("slow"), 504, "Tidal took too long to answer"),
            (httpx.ConnectError("down"), 503, "Connection error to Tidal"),
        ]:
            with self.subTest(detail=detail, status=status):
                self.tidal.replies = [reply]
                answer = await self.get("/info/?id=1")
                self.assertEqual((answer.status_code, answer.json()), (status, {"detail": detail}))

    # ── what is kept ──

    async def test_the_same_lookup_asks_tidal_once(self):
        main._catalog_cache = main.CatalogCache(10_000)
        answers = await asyncio.gather(*(self.get("/info/?id=1") for _ in range(10)))
        answers.append(await self.get("/info/?id=1"))
        self.assertEqual([a.json()["data"] for a in answers], [{"id": 1}] * 11)
        self.assertEqual(len(self.tidal.asked), 1)
        await self.get("/info/?id=2")
        await self.get("/search/?s=a")
        await self.get("/search/?s=a&offset=25")
        self.assertEqual(len(self.tidal.asked), 4)

    async def test_an_answer_is_asked_for_again_when_it_is_old(self):
        main._catalog_cache = main.CatalogCache(10_000)
        now = main.time.time()
        for path, seconds in [("/search/?s=a", 300), ("/recommendations/?id=1", 1800), ("/info/?id=1", 3600)]:
            with self.subTest(path=path):
                self.tidal.asked.clear()
                for later, asked in [(0, 1), (seconds - 5, 1), (seconds + 5, 2)]:
                    with mock.patch("main.time.time", return_value=now + later):
                        await self.get(path)
                    self.assertEqual(len(self.tidal.asked), asked)

    async def test_streams_and_lyrics_are_always_asked_for(self):
        main._catalog_cache = main.CatalogCache(10_000)
        for path in ("/track/?id=1", "/video/?id=1", "/trackManifests/?id=1", "/lyrics/?id=1"):
            with self.subTest(path=path):
                self.tidal.asked.clear()
                await self.get(path)
                await self.get(path)
                self.assertEqual(len(self.tidal.asked), 2)

    async def test_an_error_is_told_to_all_who_asked_and_not_kept(self):
        main._catalog_cache = main.CatalogCache(10_000)
        self.tidal.replies = [httpx.Response(500)]
        answers = await asyncio.gather(*(self.get("/info/?id=1") for _ in range(3)))
        self.assertEqual([a.status_code for a in answers], [500] * 3)
        self.assertEqual((await self.get("/info/?id=1")).status_code, 200)
        self.assertEqual(len(self.tidal.asked), 2)

    async def test_an_endpoint_that_writes_into_an_answer_does_not_change_it(self):
        main._catalog_cache = main.CatalogCache(10_000)
        self.tidal.replies = [httpx.Response(200, json={"title": "Album"}), httpx.Response(200, json={"items": [1, 2]})]
        first = (await self.get("/album/?id=1&limit=2")).json()
        self.assertEqual(first["data"], {"title": "Album", "items": [1, 2]})
        self.assertEqual((await self.get("/album/?id=1&limit=2")).json(), first)
        self.assertEqual([json.loads(body) for _, body in main._catalog_cache._held.values()], [{"title": "Album"}, {"items": [1, 2]}])

    async def test_the_oldest_goes_when_it_is_full(self):
        main._catalog_cache = main.CatalogCache(25)  # Three answers of eight bytes.
        for id in (1, 2, 3, 4, 4, 2, 1):
            await self.get(f"/info/?id={id}")
        self.assertEqual(len(self.tidal.asked), 5)
        self.assertEqual(main._catalog_cache._size, sum(len(body) for _, body in main._catalog_cache._held.values()))
        self.assertLessEqual(main._catalog_cache._size, 25)

    async def test_the_others_get_their_answer_when_the_first_leaves(self):
        main._catalog_cache = main.CatalogCache(10_000)
        go = asyncio.Event()

        async def fetch():
            await go.wait()
            return b"{}"

        first = asyncio.create_task(main._catalog_cache.get(("k",), 60, fetch))
        second = asyncio.create_task(main._catalog_cache.get(("k",), 60, fetch))
        await asyncio.sleep(0)
        first.cancel()
        go.set()
        self.assertEqual(await second, b"{}")

    # ── an artist's releases ──

    def discography(self, albums, singles, broken=()):
        """Answers for an artist with that many of each, a hundred at a time, but for the `broken` offsets."""

        def answer(request):
            if request.url.host == "auth.tidal.com":
                return httpx.Response(200, json={"access_token": "a", "expires_in": 3600})
            asked = request.url.params
            self.tidal.asked.append((request.url.path, asked.get("filter"), int(asked.get("offset", 0)), int(asked["limit"])))
            if request.url.path.endswith("/toptracks"):
                return httpx.Response(200, json={"items": [{"id": n} for n in range(int(asked["limit"]))]})
            start, count = (10_000, singles) if asked.get("filter") else (1, albums)
            offset, limit = int(asked.get("offset", 0)), int(asked["limit"])
            if offset in broken:
                return httpx.Response(500)
            ids = range(start + offset, start + min(offset + min(limit, 100), count))
            return httpx.Response(200, json={"items": [{"id": id} for id in ids], "totalNumberOfItems": count})

        main._http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        self.addAsyncCleanup(main._http_client.aclose)

    async def test_an_artists_releases_are_the_first_hundred_unless_more_are_asked_for(self):
        self.discography(albums=250, singles=30)
        body = (await self.get("/artist/?f=1&skip_tracks=true")).json()
        self.assertEqual((len(body["albums"]["items"]), len(body["tracks"])), (130, 15))
        self.assertEqual(len(self.tidal.asked), 3)

    async def test_all_of_an_artists_releases_in_order(self):
        self.discography(albums=250, singles=130)
        body = (await self.get("/artist/?f=1&skip_tracks=true&albums_limit=1000&tracks_limit=50")).json()
        self.assertEqual([a["id"] for a in body["albums"]["items"]], [*range(1, 251), *range(10_000, 10_130)])
        self.assertEqual(len(body["tracks"]), 50)
        self.assertEqual(len(self.tidal.asked), 6)

    async def test_releases_stop_at_the_limit(self):
        self.discography(albums=250, singles=0)
        body = (await self.get("/artist/?f=1&skip_tracks=true&albums_limit=130")).json()
        self.assertEqual(len(body["albums"]["items"]), 130)

    async def test_a_page_of_releases_that_fails_is_a_gap(self):
        self.discography(albums=250, singles=0, broken=(100,))
        body = (await self.get("/artist/?f=1&skip_tracks=true&albums_limit=1000")).json()
        self.assertEqual([a["id"] for a in body["albums"]["items"]], [*range(1, 101), *range(201, 251)])

    async def test_as_many_recommendations_as_asked_for(self):
        def answer(request):
            if request.url.host == "auth.tidal.com":
                return self.tidal(request)
            return httpx.Response(200, json={"items": [{"track": {"id": n}} for n in range(int(httpx.QueryParams(request.url.query)["limit"]))]})

        main._http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        self.addAsyncCleanup(main._http_client.aclose)
        for path, count in [("/recommendations/?id=1", 20), ("/recommendations/?id=1&limit=100", 100)]:
            self.assertEqual(len((await self.get(path)).json()["data"]["items"]), count)
        self.assertEqual((await self.get("/recommendations/?id=1&limit=101")).status_code, 422)

    def about(self, page, artist):
        """Tidal's two answers about artist 1, each a (status, body)."""

        def answer(request):
            if request.url.host == "auth.tidal.com":
                return self.tidal(request)
            if request.url.host == "openapi.tidal.com":
                return httpx.Response(artist[0], json=artist[1])
            # Without a version Tidal answers 400.
            self.assertTrue(request.headers["x-tidal-client-version"])
            return httpx.Response(page[0], json=page[1])

        main._http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        self.addAsyncCleanup(main._http_client.aclose)

    PAGE = (200, {"header": {"listeners": 256, "followersAmount": 512}, "item": {"data": {"name": "A", "picture": None, "selectedAlbumCoverFallback": "p", "popularity": 44}}})
    ARTIST = (200, {
        "data": {"attributes": {"name": "A", "popularity": 0.441, "numberOfFollowers": 512, "externalLinks": [
            {"href": "https://tiktok.com/@a", "meta": {"type": "TIKTOK"}},
            {"href": "https://tidal.com/browse/artist/1", "meta": {"type": "TIDAL_SHARING"}},
        ]}},
        "included": [{"type": "artistBiographies", "attributes": {"text": "Born.", "source": "TiVo"}}],
    })
    GONE = (404, {"status": 404, "subStatus": 2001})

    async def test_about_an_artist(self):
        self.about(self.PAGE, self.ARTIST)
        body = (await self.get("/artist/about/?id=1")).json()
        self.assertEqual((body["fans"], body["followers"], body["artist"]["popularity"], body["artist"]["picture"]), (256, 512, 44, "p"))
        self.assertEqual(body["biography"], {"text": "Born.", "source": "TiVo"})
        self.assertEqual(body["links"], [{"siteName": "TIKTOK", "url": "https://tiktok.com/@a"}])

    async def test_about_an_artist_with_half_an_answer(self):
        self.about(self.GONE, self.ARTIST)
        body = (await self.get("/artist/about/?id=1")).json()
        self.assertEqual((body["fans"], body["followers"], body["artist"]["popularity"]), (None, 512, 44))
        self.about(self.PAGE, self.GONE)
        body = (await self.get("/artist/about/?id=1")).json()
        self.assertEqual((body["fans"], body["biography"], body["links"]), (256, None, []))

    def catalog(self, answers):
        """Tidal's catalogue, each address with a (status, body) of its own, and what was asked of it."""
        asked = []

        def answer(request):
            if request.url.host == "auth.tidal.com":
                return self.tidal(request)
            asked.append(request.url)
            status, body = answers.get(request.url.path, self.GONE)
            return httpx.Response(status, json=body)

        main._http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
        self.addAsyncCleanup(main._http_client.aclose)
        return asked

    CREDITED = (200, {"rows": [
        {"modules": [{"type": "CONTRIBUTOR_HEADER", "artist": {"name": "A", "picture": "p"}}]},
        {"modules": [{"type": "ITEM_LIST_WITH_ROLES", "pagedList": {"dataApiPath": "pages/data/x?artistId=1", "limit": 50, "totalNumberOfItems": 60, "items": [{"item": {"id": 1}}]}}]},
    ]})

    async def test_what_somebody_worked_on(self):
        asked = self.catalog({"/v1/pages/contributor": self.CREDITED, "/v1/pages/data/x": (200, {"totalNumberOfItems": 60, "items": [{"item": {"id": 2}}]})})
        body = (await self.get("/artist/credits/?id=1")).json()
        self.assertEqual((body["artist"]["name"], body["totalNumberOfItems"], body["items"]), ("A", 60, [{"item": {"id": 1}}]))
        self.assertEqual(len(asked), 1)
        body = (await self.get("/artist/credits/?id=1&offset=50")).json()
        self.assertEqual(body["items"], [{"item": {"id": 2}}])
        self.assertEqual((asked[-1].params["offset"], asked[-1].params["artistId"]), ("50", "1"))

    async def test_suggestions_keep_the_account_s_own_searches(self):
        self.catalog({"/v2/suggestions/": (200, {"history": [{"query": "mine"}], "suggestions": [{"query": "a b"}], "directHits": [{"type": "ARTISTS", "value": {"id": 1}}]})})
        response = await self.get("/suggestions/?q=a")
        self.assertNotIn("mine", response.text)
        self.assertEqual((response.json()["suggestions"], len(response.json()["topHits"])), (["a b"], 1))

    async def test_a_page_goes_by_its_path_and_nothing_else_does(self):
        asked = self.catalog({"/v1/pages/genre_pop": (200, {"rows": []}), "/v1/pages/data/" + "a" * 36: (200, {"items": []})})
        self.assertEqual((await self.get("/page/?path=pages/genre_pop")).json()["page"], {"rows": []})
        self.assertEqual((await self.get("/page/?path=data/" + "a" * 36 + "&offset=50")).status_code, 200)
        self.assertEqual(asked[-1].params["offset"], "50")
        for path in ("../users/1", "genre_pop?x=1", "data/x", "https://example.com"):
            self.assertEqual((await self.get("/page/?" + str(httpx.QueryParams({"path": path})))).status_code, 400)
        self.assertEqual(len(asked), 2)

    async def test_an_album_nobody_wrote_about(self):
        self.catalog({"/v1/albums/1/review": (200, {"text": "Good.", "source": "TiVo"})})
        self.assertEqual((await self.get("/album/review/?id=1")).json()["review"], {"text": "Good.", "source": "TiVo"})
        self.assertIsNone((await self.get("/album/review/?id=2")).json()["review"])

    async def test_about_an_artist_who_is_gone(self):
        self.about(self.GONE, self.GONE)
        self.assertEqual((await self.get("/artist/about/?id=1")).status_code, 404)

    # ── who may ask ──

    async def test_a_website_is_not_let_in(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(main.app), base_url="http://hifi") as client:
            answer = await client.get("/", headers={"Origin": "https://example.com"})
        self.assertNotIn("access-control-allow-origin", answer.headers)


if __name__ == "__main__":
    unittest.main()
