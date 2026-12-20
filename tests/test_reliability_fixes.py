# -*- coding: utf-8 -*-

import logging
import socket
import unittest
from unittest.mock import MagicMock, patch

import requests

from TwitchChannelPointsMiner import TwitchChannelPointsMiner
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.classes.Matrix import Matrix
from TwitchChannelPointsMiner.classes.Settings import (
    Events,
    FollowersOrder,
    Priority,
    Settings,
)
from TwitchChannelPointsMiner.classes.Telegram import Telegram
from TwitchChannelPointsMiner.classes.Twitch import (
    CLIENT_VERSION_RETRY_BACKOFF,
    CLIENT_VERSION_TTL,
    DEFAULT_HTTP_TIMEOUT,
    Twitch,
)
from TwitchChannelPointsMiner.logger import LoggerSettings
from TwitchChannelPointsMiner.utils import internet_connection_available


def _make_twitch() -> Twitch:
    twitch = Twitch("testuser", "test-agent")
    fake_login = MagicMock()
    fake_login.get_auth_token.return_value = "fake-token"
    fake_login.get_user_id.return_value = "12345"
    twitch.twitch_login = fake_login
    return twitch


def _make_online_streamer(username: str = "streamer1") -> Streamer:
    settings = StreamerSettings()
    settings.default()
    streamer = Streamer(username, settings=settings)
    streamer.is_online = True
    streamer.online_at = 0
    streamer.stream.spade_url = "https://spade.twitch.tv/track"
    streamer.stream._Stream__last_update = 10**12
    return streamer


class TestReliabilityFixes(unittest.TestCase):
    def test_update_client_version_caching_and_backoff(self):
        twitch = _make_twitch()
        build_id_1 = "11111111-1111-1111-1111-111111111111"
        build_id_2 = "22222222-2222-2222-2222-222222222222"

        resp_1 = MagicMock(
            status_code=200, text=f'window.__twilightBuildID = "{build_id_1}"'
        )
        resp_2 = MagicMock(
            status_code=200, text=f'window.__twilightBuildID = "{build_id_2}"'
        )

        now = [1000.0]
        with patch(
            "TwitchChannelPointsMiner.classes.Twitch.time.time",
            side_effect=lambda: now[0],
        ):
            with patch.object(
                twitch.session, "get", side_effect=[resp_1, resp_2]
            ) as mock_get:
                self.assertEqual(twitch.update_client_version(), build_id_1)
                self.assertEqual(twitch.update_client_version(), build_id_1)
                self.assertEqual(mock_get.call_count, 1)
                self.assertEqual(
                    mock_get.call_args.kwargs.get("timeout"), DEFAULT_HTTP_TIMEOUT
                )

                # Still within TTL
                now[0] += CLIENT_VERSION_TTL - 10
                self.assertEqual(twitch.update_client_version(), build_id_1)
                self.assertEqual(mock_get.call_count, 1)

                # Past TTL -> refetches
                now[0] += 20
                self.assertEqual(twitch.update_client_version(), build_id_2)
                self.assertEqual(mock_get.call_count, 2)

            # Force refetch triggers even within TTL
            with patch.object(
                twitch.session, "get", return_value=resp_1
            ) as mock_get_force:
                self.assertEqual(twitch.update_client_version(force=True), build_id_1)
                self.assertEqual(mock_get_force.call_count, 1)

        # Fresh instance: RequestException triggers retry backoff before retrying
        fresh_twitch = _make_twitch()
        backoff_now = [2000.0]
        with patch(
            "TwitchChannelPointsMiner.classes.Twitch.time.time",
            side_effect=lambda: backoff_now[0],
        ):
            with patch.object(
                fresh_twitch.session,
                "get",
                side_effect=requests.exceptions.ConnectionError("boom"),
            ) as mock_get_fail:
                initial_version = fresh_twitch.client_version
                self.assertEqual(fresh_twitch.update_client_version(), initial_version)
                self.assertEqual(mock_get_fail.call_count, 1)
                # Within retry backoff -> no second GET
                backoff_now[0] += CLIENT_VERSION_RETRY_BACKOFF - 5
                self.assertEqual(fresh_twitch.update_client_version(), initial_version)
                self.assertEqual(mock_get_fail.call_count, 1)
                # Past retry backoff -> retries
                backoff_now[0] += 10
                self.assertEqual(fresh_twitch.update_client_version(), initial_version)
                self.assertEqual(mock_get_fail.call_count, 2)

    def test_post_gql_request_uses_session_and_handles_batch_exception(self):
        twitch = _make_twitch()

        fake_resp = MagicMock(status_code=200, text='{"ok": true}')
        fake_resp.json.return_value = {"ok": True}

        with patch.object(Twitch, "update_client_version", return_value="ver-1"):
            with patch.object(
                twitch.session, "post", return_value=fake_resp
            ) as mock_post:
                res = twitch.post_gql_request({"operationName": "Ping"})
                self.assertEqual(res, {"ok": True})
                self.assertEqual(
                    mock_post.call_args.kwargs.get("timeout"), DEFAULT_HTTP_TIMEOUT
                )

            # Dict payload on RequestException
            with patch.object(
                twitch.session,
                "post",
                side_effect=requests.exceptions.Timeout("timeout"),
            ):
                self.assertEqual(twitch.post_gql_request({"operationName": "Ping"}), {})

            # Batch list payload on RequestException (must not raise TypeError)
            with patch.object(
                twitch.session,
                "post",
                side_effect=requests.exceptions.ConnectionError("down"),
            ):
                self.assertEqual(twitch.post_gql_request([{"operationName": "A"}]), {})

    def test_send_minute_watched_no_busy_loop_on_empty_or_http_500(self):
        twitch = _make_twitch()
        streamer = _make_online_streamer()

        # Case 1: post_gql_request returns {} (network lost)
        sleep_mock = MagicMock(
            side_effect=lambda *a, **kw: setattr(twitch, "running", False)
        )
        conn_mock = MagicMock()
        with patch.object(Settings, "logger", LoggerSettings(save=False)):
            with patch.object(Twitch, "post_gql_request", return_value={}):
                with patch.object(
                    Twitch, "_Twitch__check_connection_handler", conn_mock
                ):
                    with patch.object(Twitch, "_Twitch__chuncked_sleep", sleep_mock):
                        twitch.running = True
                        twitch.send_minute_watched_events([streamer], [Priority.ORDER])

            conn_mock.assert_called_once()
            sleep_mock.assert_called_once()

            # Case 2: usher.ttvnw.net returns HTTP 500
            sleep_mock_500 = MagicMock(
                side_effect=lambda *a, **kw: setattr(twitch, "running", False)
            )
            token_resp = {
                "data": {
                    "streamPlaybackAccessToken": {
                        "signature": "sig",
                        "value": "val",
                    }
                }
            }
            bad_http_resp = MagicMock(status_code=500, text="error")
            with patch.object(Twitch, "post_gql_request", return_value=token_resp):
                with patch.object(
                    twitch.session, "get", return_value=bad_http_resp
                ) as mock_get:
                    with patch.object(
                        Twitch, "_Twitch__chuncked_sleep", sleep_mock_500
                    ):
                        twitch.running = True
                        twitch.send_minute_watched_events([streamer], [Priority.ORDER])

            mock_get.assert_called_once()
            sleep_mock_500.assert_called_once()

    def test_load_channel_points_context_calls_community_goals_once(self):
        twitch = _make_twitch()
        streamer = _make_online_streamer()
        streamer.settings.community_goals = True

        fake_response = {
            "data": {
                "community": {
                    "channel": {
                        "self": {
                            "communityPoints": {
                                "balance": 500,
                                "activeMultipliers": [],
                                "availableClaim": None,
                            }
                        },
                        "communityPointsSettings": {"goals": []},
                    }
                }
            }
        }
        with patch.object(Twitch, "post_gql_request", return_value=fake_response):
            with patch.object(Twitch, "contribute_to_community_goals") as mock_contrib:
                twitch.load_channel_points_context(streamer)

        mock_contrib.assert_called_once_with(streamer)

    def test_sync_campaigns_refreshes_after_30_minutes_not_15(self):
        twitch = _make_twitch()
        now = [1000.0]
        step = [0]

        def fake_sleep(seconds, chunk_size=3):
            step[0] += 1
            if step[0] == 1:
                now[0] = 1000.0 + 960.0  # 16 minutes elapsed -> should NOT refresh
            elif step[0] == 2:
                now[0] = 1000.0 + 1801.0  # >30 minutes elapsed -> SHOULD refresh
            else:
                twitch.running = False

        with patch(
            "TwitchChannelPointsMiner.classes.Twitch.time.time",
            side_effect=lambda: now[0],
        ):
            with patch.object(Twitch, "claim_all_drops_from_inventory") as mock_claim:
                with patch.object(
                    Twitch, "_Twitch__get_drops_dashboard", return_value=[]
                ):
                    with patch.object(
                        Twitch, "_Twitch__get_campaigns_details", return_value=[]
                    ):
                        with patch.object(
                            Twitch, "_Twitch__sync_campaigns", return_value=[]
                        ):
                            with patch.object(
                                Twitch,
                                "_Twitch__chuncked_sleep",
                                side_effect=fake_sleep,
                            ):
                                twitch.running = True
                                twitch.sync_campaigns([])

        # Called at t=1000 (initial) and t=2801 (>30 min), NOT at t=1960 (16 min)
        self.assertEqual(mock_claim.call_count, 2)

    def test_mine_forwards_followers_order(self):
        miner = TwitchChannelPointsMiner.__new__(TwitchChannelPointsMiner)
        with patch.object(TwitchChannelPointsMiner, "run") as mock_run:
            miner.mine(
                streamers=["abc"],
                blacklist=["xyz"],
                followers=True,
                followers_order=FollowersOrder.DESC,
            )
            mock_run.assert_called_once_with(
                streamers=["abc"],
                blacklist=["xyz"],
                followers=True,
                followers_order=FollowersOrder.DESC,
            )

    def test_noisy_loggers_silenced(self):
        self.assertEqual(logging.getLogger("urllib3").level, logging.ERROR)
        self.assertEqual(logging.getLogger("charset_normalizer").level, logging.ERROR)

    def test_internet_connection_available_preserves_default_socket_timeout(self):
        original_timeout = socket.getdefaulttimeout()
        with patch(
            "TwitchChannelPointsMiner.utils.socket.create_connection"
        ) as mock_conn:
            mock_conn.return_value.__enter__ = MagicMock(return_value=None)
            mock_conn.return_value.__exit__ = MagicMock(return_value=False)
            self.assertTrue(internet_connection_available(timeout=3))
        self.assertEqual(socket.getdefaulttimeout(), original_timeout)

        with patch(
            "TwitchChannelPointsMiner.utils.socket.create_connection",
            side_effect=OSError("unreachable"),
        ):
            self.assertFalse(internet_connection_available(timeout=3))
        self.assertEqual(socket.getdefaulttimeout(), original_timeout)

    def test_telegram_send_timeout_and_swallows_exception(self):
        tg = Telegram(chat_id=1, token="fake-token", events=[Events.DROP_CLAIM])
        with patch(
            "TwitchChannelPointsMiner.classes.Telegram.requests.post",
            side_effect=requests.exceptions.Timeout("timed out"),
        ) as mock_post:
            tg.send("hello", Events.DROP_CLAIM)
            mock_post.assert_called_once()
            self.assertEqual(mock_post.call_args.kwargs.get("timeout"), 10)

    def test_matrix_timeout_and_exception_handling(self):
        with patch(
            "TwitchChannelPointsMiner.classes.Matrix.requests.post",
            side_effect=requests.exceptions.Timeout("login timeout"),
        ) as mock_post:
            matrix = Matrix(
                username="u",
                password="p",
                homeserver="matrix.example.org",
                room_id="!room:example.org",
                events=[Events.DROP_CLAIM],
            )
            self.assertIsNone(matrix.access_token)
            mock_post.assert_called_once()
            self.assertEqual(mock_post.call_args.kwargs.get("timeout"), 10)

        matrix.access_token = "fake-token"
        with patch(
            "TwitchChannelPointsMiner.classes.Matrix.requests.post",
            side_effect=requests.exceptions.Timeout("send timeout"),
        ) as mock_send:
            matrix.send("hello", Events.DROP_CLAIM)
            mock_send.assert_called_once()
            self.assertEqual(mock_send.call_args.kwargs.get("timeout"), 10)


if __name__ == "__main__":
    unittest.main()
