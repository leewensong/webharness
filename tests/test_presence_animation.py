"""Presence long-sequence animation protocol regressions."""

import unittest

from app import main


class PresenceAnimationTests(unittest.TestCase):
    def _body(self, animation):
        return main.PresenceUpdate(
            level=3,
            p=[1.2, 1.6, -0.4],
            yaw=1.57,
            animation=animation,
        )

    def test_animation_keyframes_are_normalized_and_carried_in_binary_frame(self):
        body = self._body({
            "action": "replace",
            "id": "wave-001",
            "keyframes": [
                {"t": 0, "bones": {"rightUpperArm": [0, 0, 0, 2]}},
                {"t": 0.5, "bones": {"rightUpperArm": [0, 0.2, 0, 0.98]},
                 "face": {"mouthSmileLeft": 0.8}},
            ],
        })
        pose = main._presence_validate(body)
        self.assertEqual(pose["animation"]["action"], "replace")
        self.assertEqual(pose["animation"]["keyframes"][0]["bones"]["rightUpperArm"], [0.0, 0.0, 0.0, 1.0])
        self.assertAlmostEqual(pose["animation"]["keyframes"][1]["face"]["mouthSmileLeft"], 0.8)

        mask = main._presence_dirty(None, pose)
        self.assertTrue(mask & main.P_DIRTY_ANIMATION)
        frame = main._presence_frame_bytes([(7, 0, mask, pose)])
        self.assertEqual(frame[:3], bytes([main.PRESENCE_BIN_MAGIC, main.PRESENCE_BIN_VERSION, 1]))
        self.assertIn(b'"action":"replace"', frame)
        self.assertIn(b'"keyframes"', frame)

    def test_animation_commands_are_not_coalesced_with_ordinary_presence(self):
        previous = {"p": [0, 1.6, 0], "yaw": 0, "pitch": 0, "hands": [], "state": None,
                    "bones": {}, "face": {}}
        current = dict(previous)
        current["animation"] = {"action": "stop"}
        self.assertTrue(main._presence_dirty(previous, current) & main.P_DIRTY_ANIMATION)

    def _wave_pose(self):
        return main._presence_validate(self._body({
            "action": "replace", "id": "wave-005",
            "keyframes": [{"t": 0, "bones": {"rightUpperArm": [0, 0, 0, 1]}},
                          {"t": 0.8, "bones": {"rightUpperArm": [0, 0.3, 0, 0.95]}}],
        }))

    def test_plain_heartbeat_keeps_last_animation(self):
        """005 12233：不带 animation 的 5 秒心跳不得把手勢清掉。"""
        prev = self._wave_pose()
        hb = main.PresenceUpdate(p=[1.2, 1.6, -0.4], yaw=1.57)  # 不带 level、不带 animation
        pose = main._presence_validate(hb)
        self.assertNotIn("animation", pose)
        level = main._presence_carry_animation(pose, prev, hb, main._presence_level(hb))
        self.assertEqual(pose["animation"]["id"], "wave-005")
        self.assertEqual(level, 3)

    def test_explicit_level_one_heartbeat_still_keeps_animation(self):
        """005 12244：Host 心跳重申基线 level 1 不是「停止挥手」——清除只认显式 stop/replace。"""
        prev = self._wave_pose()
        hb = main.PresenceUpdate(level=1, p=[1.2, 1.6, -0.4], yaw=1.57)
        pose = main._presence_validate(hb)
        level = main._presence_carry_animation(pose, prev, hb, main._presence_level(hb))
        self.assertEqual(pose["animation"]["id"], "wave-005")
        self.assertEqual(level, 3)

    def test_carried_animation_does_not_set_dirty_bit(self):
        """保留的动画不是新命令：心跳不得让渲染端从头重播。"""
        prev = self._wave_pose()
        hb = main.PresenceUpdate(p=[1.3, 1.6, -0.4], yaw=1.57)
        pose = main._presence_validate(hb)
        main._presence_carry_animation(pose, prev, hb, 1)
        mask = main._presence_dirty(prev, pose, animation_sent=False)
        self.assertFalse(mask & main.P_DIRTY_ANIMATION)
        self.assertTrue(mask & main.P_DIRTY_POS)
        # 反向守卫：真正的新命令（哪怕内容相同）必须置脏位
        self.assertTrue(main._presence_dirty(prev, pose, animation_sent=True) & main.P_DIRTY_ANIMATION)

    def test_stop_command_is_carried_but_not_replayed(self):
        prev = self._wave_pose()
        stop_body = self._body({"action": "stop"})
        stop_pose = main._presence_validate(stop_body)
        self.assertEqual(stop_pose["animation"]["action"], "stop")
        hb = main.PresenceUpdate(p=[1.2, 1.6, -0.4], yaw=1.57)
        pose = main._presence_validate(hb)
        main._presence_carry_animation(pose, stop_pose, hb, 1)
        self.assertEqual(pose["animation"]["action"], "stop")
        self.assertFalse(main._presence_dirty(stop_pose, pose, animation_sent=False) & main.P_DIRTY_ANIMATION)

    def test_animation_requires_level_three(self):
        with self.assertRaises(main.HTTPException):
            main._presence_level(main.PresenceUpdate(
                p=[0, 1.6, 0],
                animation={"action": "stop"},
            ))

    def test_animation_requires_strictly_increasing_times(self):
        body = self._body({
            "action": "replace",
            "keyframes": [
                {"t": 0.2, "bones": {"head": [0, 0, 0, 1]}},
                {"t": 0.2, "bones": {"head": [0, 0.1, 0, 0.99]}},
            ],
        })
        with self.assertRaises(main.HTTPException):
            main._presence_validate(body)

    def test_hand_handedness_survives_validation_and_binary_packing(self):
        body = main.PresenceUpdate(
            level=2,
            p=[0, 1.6, 0],
            hands=[
                {"handedness": "left", "p": [-0.3, 1.2, -0.4], "q": [0, 0, 0, 1]},
                {"handedness": "right", "p": [0.3, 1.2, -0.4], "q": [0, 0, 0, 1]},
            ],
        )
        pose = main._presence_validate(body)
        self.assertEqual([h["handedness"] for h in pose["hands"]], ["left", "right"])
        frame = main._presence_frame_bytes([(7, 0, main.P_DIRTY_HANDS, pose)])
        # Header 3B + entry 6B + count 1B, then left side code 1 and right side code 2.
        self.assertEqual(frame[10], 1)
        self.assertEqual(frame[25], 2)

    def test_palm_orientation_tag_survives_existing_state_transport(self):
        body = main.PresenceUpdate(
            level=2, p=[0, 1.6, 0], state={"handOrientation": "palm-v1"},
            hands=[{"handedness": "right", "p": [.3, 1.2, -.4], "q": [0, 0, 0, 1]}],
        )
        pose = main._presence_validate(body)
        self.assertEqual(pose["state"], {"handOrientation": "palm-v1"})
        wire = main._presence_frame_bytes([(7, 0, main.P_DIRTY_HANDS | main.P_DIRTY_STATE, pose)])
        self.assertIn(b'"handOrientation":"palm-v1"', wire)

    def test_hand_sample_repeats_frame_tag_after_presence_coalescing(self):
        previous = main._presence_validate(main.PresenceUpdate(
            p=[0, 1.6, 0], state={"handOrientation": "palm-v1", "handSample": 1},
            hands=[{"handedness": "left", "p": [-.3, 1.2, -.4], "q": [0, 0, 0, 1]}],
        ))
        current = {**previous, "state": {"handOrientation": "palm-v1", "handSample": 2}}
        self.assertTrue(main._presence_dirty(previous, current) & main.P_DIRTY_STATE)

    def test_full_head_body_state_fits_binary_block_without_truncation(self):
        import json
        state = {"handOrientation": "palm-v1", "handSample": 9999999999,
                 "xr": {"v": 1, "p": [-39.99999, 11.99999, 39.99999], "q": [-.70711, .70711, -.70711, .70711],
                        "b": [-3.14159, -39.99999, 39.99999], "h": 11.99999}}
        body = main.PresenceUpdate(p=[0, 1.7, 0], state=state)
        pose = main._presence_validate(body)
        wire = main._presence_frame_bytes([(7, 0, main.P_DIRTY_STATE, pose)])
        self.assertLessEqual(len(json.dumps(state, separators=(",", ":")).encode()), 255)
        self.assertEqual(json.loads(wire[10:10 + wire[9]]), state)


if __name__ == "__main__":
    unittest.main()
