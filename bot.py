from __future__ import annotations

import argparse
import asyncio
import ctypes
import math
import random
import sys
import time
from enum import Enum, auto

import cv2
import mss
import numpy as np
import pydirectinput
from winrt.windows.globalization import Language
from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.storage.streams import DataWriter


CAPTURE_REGION: dict[str, int] | None = None
MONITOR_INDEX: int = 1

OCR_LANGUAGES: list[str] = ["ru"]
IMAGE_SCALE: float = 1.0

SCAN_INTERVAL_SEC: float = 0.30
MOVEMENT_TICK_SEC: float = 0.02

WAIT_AFTER_CONNECT_SEC: float = 40.0
WAIT_BEFORE_JUMP_SEC: float = 15.0
POST_CLICK_DELAY_SEC: float = 2.0
POST_MATCH_SPACE_COOLDOWN_SEC: float = 1.2

MOVE_SEGMENT_MIN_SEC: float = 0.9
MOVE_SEGMENT_MAX_SEC: float = 2.6
MOVE_PAUSE_CHANCE: float = 0.14
MOVE_PAUSE_MIN_SEC: float = 0.15
MOVE_PAUSE_MAX_SEC: float = 0.55

SPRINT_CHANCE: float = 0.60
JUMP_INTERVAL_MIN_SEC: float = 2.8
JUMP_INTERVAL_MAX_SEC: float = 7.5
LMB_INTERVAL_MIN_SEC: float = 5.5
LMB_INTERVAL_MAX_SEC: float = 14.0

CAMERA_TURN_INTERVAL_MIN_SEC: float = 1.2
CAMERA_TURN_INTERVAL_MAX_SEC: float = 4.0
CAMERA_TURN_DURATION_MIN_SEC: float = 0.25
CAMERA_TURN_DURATION_MAX_SEC: float = 0.70
CAMERA_YAW_MIN_PX: int = 25
CAMERA_YAW_MAX_PX: int = 220
CAMERA_PITCH_DRIFT_LIMIT_PX: int = 25

KEY_HOLD_SEC: float = 0.08

TEXT_PLAY = "играть"
TEXT_PLAY_AGAIN = "играть снова"
TEXT_CONTINUE = "продолжить"
TEXT_SKIP = "пропустить"
TEXT_SEARCHING = "поиск сервера"
TEXT_CONNECTING = "подключение"
TEXT_WAITING_PLAYERS = "ожидание игроков"
TEXT_JUMP = "выпрыгнуть"

PLAY_BUTTON_ZONE: tuple[float, float, float, float] = (0.0, 0.50, 0.55, 1.0)
CONTINUE_BUTTON_ZONE: tuple[float, float, float, float] = (0.40, 0.55, 1.0, 1.0)
PLAY_AGAIN_ZONE: tuple[float, float, float, float] = (0.45, 0.20, 1.0, 1.0)

pydirectinput.FAILSAFE = True
pydirectinput.PAUSE = 0.01

VK_F8 = 0x77
VK_F9 = 0x78

WEIGHTED_MOVEMENT_PATTERNS: list[tuple[tuple[str, ...], float]] = [
    (("w",), 0.38),
    (("w", "a"), 0.20),
    (("w", "d"), 0.20),
    (("a",), 0.08),
    (("d",), 0.08),
    (("s",), 0.04),
    (("s", "a"), 0.01),
    (("s", "d"), 0.01),
]


class BotState(Enum):
    FIND_PLAY = auto()
    WAIT_CONNECT = auto()
    WAIT_PLAYERS = auto()
    FIND_JUMP = auto()
    WAIT_AND_JUMP = auto()
    GAMEPLAY_MOVE = auto()
    POST_MATCH = auto()


class StopRequested(Exception):
    pass


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class HotkeyTracker:
    def __init__(self) -> None:
        self._prev_state: dict[int, bool] = {}

    def just_pressed(self, vk_code: int) -> bool:
        is_down = bool(ctypes.windll.user32.GetAsyncKeyState(vk_code) & 0x8000)
        was_down = self._prev_state.get(vk_code, False)
        self._prev_state[vk_code] = is_down
        return is_down and not was_down


class InputController:
    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        self.held_keys: set[str] = set()
        self.lmb_held: bool = False

    def press_key(self, key: str, hold_sec: float = KEY_HOLD_SEC) -> None:
        if self.dry_run:
            print(f"[DRY-RUN] Нажатие клавиши: {key}")
            return
        pydirectinput.keyDown(key, _pause=False)
        time.sleep(hold_sec)
        pydirectinput.keyUp(key, _pause=False)

    def key_down(self, key: str) -> None:
        if key in self.held_keys:
            return
        if not self.dry_run:
            pydirectinput.keyDown(key, _pause=False)
        self.held_keys.add(key)

    def key_up(self, key: str) -> None:
        if key not in self.held_keys:
            return
        if not self.dry_run:
            try:
                pydirectinput.keyUp(key, _pause=False)
            except Exception:
                pass
        self.held_keys.discard(key)

    def set_held_keys(self, target_keys: set[str]) -> None:
        to_release = self.held_keys - target_keys
        to_press = target_keys - self.held_keys
        for k in to_release:
            self.key_up(k)
        for k in to_press:
            self.key_down(k)

    def mouse_down_left(self) -> None:
        if self.lmb_held:
            return
        if not self.dry_run:
            pydirectinput.mouseDown(button="left", _pause=False)
        self.lmb_held = True

    def mouse_up_left(self) -> None:
        if not self.lmb_held:
            return
        if not self.dry_run:
            try:
                pydirectinput.mouseUp(button="left", _pause=False)
            except Exception:
                pass
        self.lmb_held = False

    def move_camera_relative(self, dx: int, dy: int) -> None:
        if dx == 0 and dy == 0:
            return
        if self.dry_run:
            return
        pydirectinput.moveRel(int(dx), int(dy), relative=True, _pause=False)

    def click_at(self, x: int, y: int, button: str = "left") -> None:
        if self.dry_run:
            print(f"[DRY-RUN] Клик мышью ({button}) по координатам ({x}, {y})")
            return
        pydirectinput.moveTo(int(x), int(y))
        time.sleep(0.05)
        pydirectinput.click(button=button)

    def release_all(self) -> None:
        for k in list(self.held_keys):
            self.key_up(k)
        self.mouse_up_left()


class WindowsOcrReader:
    def __init__(self, languages: list[str]) -> None:
        self._engines: list[tuple[str, OcrEngine]] = []
        for tag in languages:
            lang = Language(tag)
            if not OcrEngine.is_language_supported(lang):
                print(
                    f"[WARN] Язык OCR '{tag}' не поддерживается в Windows.",
                    file=sys.stderr,
                )
                continue
            engine = OcrEngine.try_create_from_language(lang)
            if engine is not None:
                self._engines.append((tag, engine))

        if not self._engines:
            raise RuntimeError("Не удалось инициализировать Windows OCR.")
        self._loop = asyncio.new_event_loop()

    def close(self) -> None:
        if not self._loop.is_closed():
            self._loop.close()

    def recognize(
        self,
        bgr_image: np.ndarray,
        offset_x: int = 0,
        offset_y: int = 0,
        scale: float = 1.0,
    ) -> tuple[str, list[dict]]:
        if scale != 1.0:
            bgr_image = cv2.resize(
                bgr_image,
                None,
                fx=scale,
                fy=scale,
                interpolation=cv2.INTER_CUBIC,
            )

        rgba = cv2.cvtColor(bgr_image, cv2.COLOR_BGR2RGBA)
        height, width = rgba.shape[:2]

        writer = DataWriter()
        writer.write_bytes(rgba.tobytes())
        bitmap = SoftwareBitmap.create_copy_from_buffer(
            writer.detach_buffer(),
            BitmapPixelFormat.RGBA8,
            width,
            height,
        )

        all_lines: list[str] = []
        all_words: list[dict] = []

        for _, engine in self._engines:
            result = self._loop.run_until_complete(
                self._await_winrt(engine.recognize_async(bitmap))
            )
            if result.text:
                all_lines.append(result.text)
            for line in result.lines:
                for word in line.words:
                    rect = word.bounding_rect
                    all_words.append(
                        {
                            "text": word.text,
                            "box": (
                                int(rect.x / scale) + offset_x,
                                int(rect.y / scale) + offset_y,
                                max(1, int(rect.width / scale)),
                                max(1, int(rect.height / scale)),
                            ),
                        }
                    )

        return "\n".join(all_lines), all_words

    @staticmethod
    async def _await_winrt(awaitable):
        return await awaitable


def box_center(box: tuple[int, int, int, int]) -> tuple[int, int]:
    x, y, w, h = box
    return x + w // 2, y + h // 2


def is_box_in_zone(
    box: tuple[int, int, int, int],
    region: dict[str, int] | None,
    zone: tuple[float, float, float, float],
) -> bool:
    if region is None:
        return True
    x_min_f, y_min_f, x_max_f, y_max_f = zone
    cx, cy = box_center(box)
    rel_x = (cx - region["left"]) / max(1, region["width"])
    rel_y = (cy - region["top"]) / max(1, region["height"])
    return x_min_f <= rel_x <= x_max_f and y_min_f <= rel_y <= y_max_f


def find_all_phrase_boxes(phrase: str, words: list[dict]) -> list[tuple[int, int, int, int]]:
    tokens = [t.lower() for t in phrase.split() if t.strip()]
    if not tokens or not words:
        return []

    word_texts = [w["text"].lower() for w in words]
    matches: list[tuple[int, int, int, int]] = []

    if len(tokens) == 1:
        needle = tokens[0]
        for idx, wt in enumerate(word_texts):
            if needle in wt:
                matches.append(words[idx]["box"])
        return matches

    span = len(tokens)
    for i in range(len(words) - span + 1):
        if all(tokens[j] in word_texts[i + j] for j in range(span)):
            boxes = [words[i + j]["box"] for j in range(span)]
            x1 = min(b[0] for b in boxes)
            y1 = min(b[1] for b in boxes)
            x2 = max(b[0] + b[2] for b in boxes)
            y2 = max(b[1] + b[3] for b in boxes)
            matches.append((x1, y1, x2 - x1, y2 - y1))

    return matches


def find_phrase_box(
    phrase: str,
    words: list[dict],
    region: dict[str, int] | None = None,
    zone: tuple[float, float, float, float] | None = None,
) -> tuple[int, int, int, int] | None:
    matches = find_all_phrase_boxes(phrase, words)
    if zone is not None and region is not None:
        matches = [b for b in matches if is_box_in_zone(b, region, zone)]
    return matches[0] if matches else None


def find_play_button_box(
    words: list[dict],
    region: dict[str, int] | None,
    zone: tuple[float, float, float, float] = PLAY_BUTTON_ZONE,
) -> tuple[int, int, int, int] | None:
    candidates: list[tuple[int, int, int, int]] = []
    for idx, word in enumerate(words):
        if TEXT_PLAY not in word["text"].lower():
            continue
        if idx + 1 < len(words) and "снова" in words[idx + 1]["text"].lower():
            continue
        if is_box_in_zone(word["box"], region, zone):
            candidates.append(word["box"])

    if not candidates:
        return None
    return max(candidates, key=lambda b: (b[3], b[1]))


class GameplayMover:
    def __init__(self, controller: InputController) -> None:
        self.controller = controller
        self._patterns = [p for p, _ in WEIGHTED_MOVEMENT_PATTERNS]
        self._weights = [w for _, w in WEIGHTED_MOVEMENT_PATTERNS]

        self._move_phase_end: float = 0.0
        self._is_paused_step: bool = False

        self._next_jump_at: float = 0.0
        self._jump_release_at: float = 0.0

        self._next_lmb_at: float = 0.0
        self._lmb_release_at: float = 0.0

        self._next_turn_at: float = 0.0
        self._turn_active: bool = False
        self._turn_start: float = 0.0
        self._turn_duration: float = 0.0
        self._turn_total_dx: int = 0
        self._turn_total_dy: int = 0
        self._turn_sent_dx: int = 0
        self._turn_sent_dy: int = 0
        self._pitch_offset: int = 0

    def reset(self) -> None:
        self.controller.release_all()
        self._move_phase_end = 0.0
        self._is_paused_step = False
        self._jump_release_at = 0.0
        self._lmb_release_at = 0.0
        self._turn_active = False
        self._pitch_offset = 0

    def _schedule_initial_timers(self, now: float) -> None:
        if self._next_jump_at == 0.0:
            self._next_jump_at = now + random.uniform(1.5, JUMP_INTERVAL_MAX_SEC)
        if self._next_lmb_at == 0.0:
            self._next_lmb_at = now + random.uniform(3.0, LMB_INTERVAL_MAX_SEC)
        if self._next_turn_at == 0.0:
            self._next_turn_at = now + random.uniform(0.8, CAMERA_TURN_INTERVAL_MAX_SEC)

    def _update_movement(self, now: float) -> None:
        if now < self._move_phase_end:
            return

        if not self._is_paused_step and random.random() < MOVE_PAUSE_CHANCE:
            for k in ("w", "a", "s", "d", "shift"):
                self.controller.key_up(k)
            self._is_paused_step = True
            self._move_phase_end = now + random.uniform(MOVE_PAUSE_MIN_SEC, MOVE_PAUSE_MAX_SEC)
            return

        self._is_paused_step = False
        chosen_wasd = set(random.choices(self._patterns, weights=self._weights, k=1)[0])
        if "w" in chosen_wasd and random.random() < SPRINT_CHANCE:
            chosen_wasd.add("shift")

        target = set(chosen_wasd)
        if self._jump_release_at > now:
            target.add("space")

        self.controller.set_held_keys(target)
        self._move_phase_end = now + random.uniform(MOVE_SEGMENT_MIN_SEC, MOVE_SEGMENT_MAX_SEC)
        if self.controller.dry_run:
            print(f"[DRY-RUN] Движение: {'+'.join(sorted(chosen_wasd))}")

    def _update_jump(self, now: float) -> None:
        if self._jump_release_at > 0.0 and now >= self._jump_release_at:
            self.controller.key_up("space")
            self._jump_release_at = 0.0

        if now >= self._next_jump_at and self._jump_release_at == 0.0:
            self.controller.key_down("space")
            self._jump_release_at = now + random.uniform(0.06, 0.11)
            self._next_jump_at = now + random.uniform(JUMP_INTERVAL_MIN_SEC, JUMP_INTERVAL_MAX_SEC)
            if self.controller.dry_run:
                print("[DRY-RUN] Прыжок (Space)")

    def _update_lmb(self, now: float) -> None:
        if self._lmb_release_at > 0.0 and now >= self._lmb_release_at:
            self.controller.mouse_up_left()
            self._lmb_release_at = 0.0

        if now >= self._next_lmb_at and self._lmb_release_at == 0.0:
            self.controller.mouse_down_left()
            self._lmb_release_at = now + random.uniform(0.06, 0.22)
            self._next_lmb_at = now + random.uniform(LMB_INTERVAL_MIN_SEC, LMB_INTERVAL_MAX_SEC)
            if self.controller.dry_run:
                print("[DRY-RUN] Клик/удар ЛКМ")

    def _update_camera(self, now: float) -> None:
        if not self._turn_active and now >= self._next_turn_at:
            direction = random.choice((-1, 1))
            yaw = direction * random.randint(CAMERA_YAW_MIN_PX, CAMERA_YAW_MAX_PX)

            desired_pitch = random.randint(-12, 12) - int(self._pitch_offset * 0.7)
            next_pitch = max(
                -CAMERA_PITCH_DRIFT_LIMIT_PX,
                min(CAMERA_PITCH_DRIFT_LIMIT_PX, self._pitch_offset + desired_pitch),
            )
            dy = next_pitch - self._pitch_offset

            self._turn_active = True
            self._turn_start = now
            self._turn_duration = random.uniform(CAMERA_TURN_DURATION_MIN_SEC, CAMERA_TURN_DURATION_MAX_SEC)
            self._turn_total_dx = yaw
            self._turn_total_dy = dy
            self._turn_sent_dx = 0
            self._turn_sent_dy = 0
            if self.controller.dry_run:
                print(f"[DRY-RUN] Плавный поворот камеры: dx={yaw}, dy={dy}")

        if self._turn_active:
            progress = min(1.0, (now - self._turn_start) / max(0.01, self._turn_duration))
            eased = 0.5 - 0.5 * math.cos(math.pi * progress)

            target_dx = int(round(self._turn_total_dx * eased))
            target_dy = int(round(self._turn_total_dy * eased))
            step_dx = target_dx - self._turn_sent_dx
            step_dy = target_dy - self._turn_sent_dy

            if step_dx != 0 or step_dy != 0:
                self.controller.move_camera_relative(step_dx, step_dy)
                self._turn_sent_dx += step_dx
                self._turn_sent_dy += step_dy
                self._pitch_offset += step_dy

            if progress >= 1.0:
                self._turn_active = False
                self._next_turn_at = now + random.uniform(
                    CAMERA_TURN_INTERVAL_MIN_SEC,
                    CAMERA_TURN_INTERVAL_MAX_SEC,
                )

    def tick(self) -> None:
        now = time.monotonic()
        self._schedule_initial_timers(now)
        self._update_movement(now)
        self._update_jump(now)
        self._update_lmb(now)
        self._update_camera(now)


def select_region_interactively(monitor_index: int = MONITOR_INDEX) -> None:
    with mss.MSS() as sct:
        monitor = sct.monitors[monitor_index]
        raw = np.array(sct.grab(monitor))
        frame = cv2.cvtColor(raw, cv2.COLOR_BGRA2BGR)

    window_name = "Select ROI (ENTER/SPACE to confirm, C to cancel)"
    cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
    cv2.setWindowProperty(window_name, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN)
    x, y, w, h = cv2.selectROI(window_name, frame, showCrosshair=True, fromCenter=False)
    cv2.destroyAllWindows()

    if w <= 0 or h <= 0:
        print("Выбор области отменён.")
        return

    region = {
        "left": int(monitor["left"] + x),
        "top": int(monitor["top"] + y),
        "width": int(w),
        "height": int(h),
    }
    print("\nСкопируйте эту строку в CAPTURE_REGION в файле bot.py:")
    print(f"CAPTURE_REGION = {region}")


def draw_debug_overlay(
    frame: np.ndarray,
    words: list[dict],
    offset_x: int,
    offset_y: int,
    state_label: str,
    paused: bool,
) -> np.ndarray:
    preview = frame.copy()
    for w in words:
        x, y, bw, bh = w["box"]
        lx = x - offset_x
        ly = y - offset_y
        cv2.rectangle(preview, (lx, ly), (lx + bw, ly + bh), (0, 255, 0), 1)
        cv2.putText(
            preview,
            w["text"],
            (lx, max(12, ly - 4)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            (0, 255, 0),
            1,
        )
    status = f"PAUSED | {state_label}" if paused else f"{state_label} (F8 pause / F9 quit)"
    cv2.putText(preview, status, (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 200, 255), 2)
    return preview


class MatchBotRunner:
    def __init__(self, dry_run: bool = False, debug: bool = False) -> None:
        self.dry_run = dry_run
        self.debug = debug
        self.controller = InputController(dry_run=dry_run)
        self.mover = GameplayMover(self.controller)
        self.hotkeys = HotkeyTracker()
        self.paused = False

        self.state = BotState.FIND_PLAY
        self.last_logged_text: str = ""
        self.saw_searching: bool = False
        self.last_post_space_at: float = 0.0
        self.last_post_label: str = ""

    def check_hotkeys(self) -> None:
        if self.hotkeys.just_pressed(VK_F9):
            raise StopRequested()
        if self.hotkeys.just_pressed(VK_F8):
            self.paused = not self.paused
            if self.paused:
                self.mover.reset()
                print("[STATE] Пауза (все клавиши отпущены). Нажмите F8 для продолжения.")
            else:
                print("[STATE] Работа возобновлена.")

    def interruptible_wait(self, seconds: float, label: str) -> None:
        remaining = seconds
        last_tick = time.monotonic()
        last_report = int(remaining) + 1

        while remaining > 0:
            self.check_hotkeys()
            now = time.monotonic()
            dt = now - last_tick
            last_tick = now

            if not self.paused:
                remaining -= dt
                sec_left = max(0, int(remaining))
                if sec_left != last_report and (sec_left % 5 == 0 or sec_left <= 3):
                    print(f"[{label}] Осталось ~{sec_left} сек...")
                    last_report = sec_left
            if self.debug:
                cv2.waitKey(1)
            time.sleep(0.1)

    def _enter_wait_connect_after_play_again(self, box: tuple[int, int, int, int]) -> None:
        self.mover.reset()
        self.last_post_label = ""
        cx, cy = box_center(box)
        print(f"[ACTION] Найдена кнопка «Играть снова» -> клик в ({cx}, {cy}).")
        self.controller.click_at(cx, cy)
        self.saw_searching = False
        self.state = BotState.WAIT_CONNECT
        print("[STATE] Ожидание поиска матча и нового «Подключение»...")
        self.interruptible_wait(POST_CLICK_DELAY_SEC, "Перезапуск")

    def _press_post_match_space(self, label: str) -> None:
        now = time.monotonic()
        if (
            label == self.last_post_label
            and now - self.last_post_space_at < POST_MATCH_SPACE_COOLDOWN_SEC
        ):
            return
        self.last_post_label = label
        self.last_post_space_at = now
        print(f"[ACTION] Обнаружено «{label}» -> нажимаю Пробел.")
        self.controller.press_key("space")

    def handle_frame_ocr(
        self,
        text: str,
        words: list[dict],
        region: dict[str, int] | None = None,
    ) -> None:
        text_low = text.lower()
        clean = " | ".join(line.strip() for line in text.splitlines() if line.strip())
        if clean and clean != self.last_logged_text:
            self.last_logged_text = clean

        if self.state == BotState.FIND_PLAY:
            if TEXT_PLAY in text_low:
                box = find_play_button_box(words, region)
                if box:
                    cx, cy = box_center(box)
                    print(f"[ACTION] Найдена кнопка «ИГРАТЬ» (снизу слева) -> клик в ({cx}, {cy}).")
                    self.controller.click_at(cx, cy)
                    self.saw_searching = False
                    self.state = BotState.WAIT_CONNECT
                    print("[STATE] Ожидание «Поиск сервера» -> «Подключение»...")
                    self.interruptible_wait(POST_CLICK_DELAY_SEC, "Переход")

        elif self.state == BotState.WAIT_CONNECT:
            if not self.saw_searching and (
                TEXT_SEARCHING in text_low
                or ("поиск" in text_low and "матча" in text_low)
            ):
                self.saw_searching = True
                print("[OCR] Идёт поиск сервера / нового матча...")

            if TEXT_CONNECTING in text_low:
                print("[OCR] Замечено: «Подключение» -> жду 40 секунд («Ожидание игроков»)...")
                self.state = BotState.WAIT_PLAYERS
                self.interruptible_wait(WAIT_AFTER_CONNECT_SEC, "Ожидание игроков")
                self.state = BotState.FIND_JUMP
                print("[STATE] 40 сек прошли. Ищу надпись «Выпрыгнуть»...")
            elif TEXT_WAITING_PLAYERS in text_low:
                print("[OCR] Сразу замечено «Ожидание игроков» -> жду 40 секунд...")
                self.state = BotState.WAIT_PLAYERS
                self.interruptible_wait(WAIT_AFTER_CONNECT_SEC, "Ожидание игроков")
                self.state = BotState.FIND_JUMP
                print("[STATE] 40 сек прошли. Ищу надпись «Выпрыгнуть»...")
            elif TEXT_JUMP in text_low:
                print("[OCR] Сразу замечено «Выпрыгнуть» -> жду 15 секунд перед прыжком...")
                self.state = BotState.WAIT_AND_JUMP
                self.interruptible_wait(WAIT_BEFORE_JUMP_SEC, "До прыжка")
                print("[ACTION] Нажимаю Пробел (выпрыгиваю)!")
                self.controller.press_key("space")
                self.mover.reset()
                self.state = BotState.GAMEPLAY_MOVE
                print("[STATE] Движение (WASD + Shift + Прыжки + Камера + ЛКМ)...")

        elif self.state == BotState.FIND_JUMP:
            if TEXT_JUMP in text_low:
                print("[OCR] Найдена надпись «Выпрыгнуть» -> жду 15 секунд...")
                self.state = BotState.WAIT_AND_JUMP
                self.interruptible_wait(WAIT_BEFORE_JUMP_SEC, "До прыжка")
                print("[ACTION] Нажимаю Пробел (выпрыгиваю)!")
                self.controller.press_key("space")
                self.mover.reset()
                self.state = BotState.GAMEPLAY_MOVE
                print("[STATE] Движение (WASD + Shift + Прыжки + Камера + ЛКМ)...")

        elif self.state == BotState.GAMEPLAY_MOVE:
            if TEXT_PLAY_AGAIN in text_low:
                box = find_phrase_box(TEXT_PLAY_AGAIN, words, region, PLAY_AGAIN_ZONE)
                if box is None:
                    box = find_phrase_box(TEXT_PLAY_AGAIN, words)
                if box:
                    self._enter_wait_connect_after_play_again(box)
                    return

            if TEXT_SKIP in text_low:
                self.mover.reset()
                self.state = BotState.POST_MATCH
                print("[STATE] Конец матча -> пропускаем экраны (Пробел)...")
                self._press_post_match_space("Пропустить")
                return

            if TEXT_CONTINUE in text_low:
                box = find_phrase_box(TEXT_CONTINUE, words, region, CONTINUE_BUTTON_ZONE)
                if box:
                    self.mover.reset()
                    self.state = BotState.POST_MATCH
                    print("[STATE] Конец матча -> жмём «Продолжить» (Пробел)...")
                    self._press_post_match_space("Продолжить")
                    return

        elif self.state == BotState.POST_MATCH:
            if TEXT_PLAY_AGAIN in text_low:
                box = find_phrase_box(TEXT_PLAY_AGAIN, words, region, PLAY_AGAIN_ZONE)
                if box is None:
                    box = find_phrase_box(TEXT_PLAY_AGAIN, words)
                if box:
                    self._enter_wait_connect_after_play_again(box)
                    return

            if TEXT_SKIP in text_low:
                self._press_post_match_space("Пропустить")
            elif TEXT_CONTINUE in text_low:
                self._press_post_match_space("Продолжить")
            elif TEXT_CONNECTING in text_low:
                print("[OCR] Замечено: «Подключение» -> жду 40 секунд...")
                self.state = BotState.WAIT_PLAYERS
                self.interruptible_wait(WAIT_AFTER_CONNECT_SEC, "Ожидание игроков")
                self.state = BotState.FIND_JUMP

    def run_live(self) -> None:
        reader = WindowsOcrReader(OCR_LANGUAGES)
        print("Бот запущен.")
        print("  F8 — Пауза / Продолжить")
        print("  F9 — Выход")
        if self.dry_run:
            print("  Режим --dry-run: реальные нажатия и клики отключены.")
        print("[STATE] Ищу кнопку «ИГРАТЬ» (снизу слева)...")

        last_ocr_time = 0.0
        last_words: list[dict] = []

        try:
            with mss.MSS() as sct:
                region = CAPTURE_REGION or sct.monitors[MONITOR_INDEX]
                offset_x = region["left"]
                offset_y = region["top"]

                while True:
                    self.check_hotkeys()

                    if self.paused:
                        time.sleep(0.1)
                        if self.debug and (cv2.waitKey(1) & 0xFF == 27):
                            break
                        continue

                    if self.state == BotState.GAMEPLAY_MOVE:
                        self.mover.tick()

                    now = time.monotonic()
                    if now - last_ocr_time >= SCAN_INTERVAL_SEC:
                        last_ocr_time = now
                        try:
                            raw = np.array(sct.grab(region))
                        except mss.exception.ScreenShotError:
                            time.sleep(0.1)
                            continue

                        frame = cv2.cvtColor(raw, cv2.COLOR_BGRA2BGR)
                        text, words = reader.recognize(
                            frame,
                            offset_x=offset_x,
                            offset_y=offset_y,
                            scale=IMAGE_SCALE,
                        )
                        last_words = words
                        self.handle_frame_ocr(text, words, region=region)

                        if self.debug:
                            preview = draw_debug_overlay(
                                frame,
                                last_words,
                                offset_x,
                                offset_y,
                                self.state.name,
                                self.paused,
                            )
                            if preview.shape[1] > 1280:
                                scale_ui = 1280 / preview.shape[1]
                                preview = cv2.resize(
                                    preview,
                                    None,
                                    fx=scale_ui,
                                    fy=scale_ui,
                                )
                            cv2.imshow("Screen OCR Debug", preview)
                            if cv2.waitKey(1) & 0xFF == 27:
                                break

                    time.sleep(MOVEMENT_TICK_SEC if self.state == BotState.GAMEPLAY_MOVE else 0.05)

        except StopRequested:
            print("Выход по F9.")
        except pydirectinput.FailSafeException:
            print("Остановка по FailSafe (курсор в левом верхнем углу экрана).")
        except KeyboardInterrupt:
            print("Остановка по Ctrl+C.")
        finally:
            self.mover.reset()
            reader.close()
            if self.debug:
                cv2.destroyAllWindows()


def test_single_image(image_path: str) -> None:
    frame = cv2.imread(image_path)
    if frame is None:
        raise FileNotFoundError(f"Не удалось открыть изображение: {image_path}")

    reader = WindowsOcrReader(OCR_LANGUAGES)
    try:
        text, words = reader.recognize(frame, scale=IMAGE_SCALE)
        print("=== Распознанный текст ===")
        print(text.strip() or "<текст не найден>")
        print("==========================")
        for label, phrase in [
            ("Кнопка ИГРАТЬ", TEXT_PLAY),
            ("Поиск сервера", TEXT_SEARCHING),
            ("Подключение", TEXT_CONNECTING),
            ("Ожидание игроков", TEXT_WAITING_PLAYERS),
            ("Выпрыгнуть", TEXT_JUMP),
            ("Продолжить", TEXT_CONTINUE),
            ("Пропустить", TEXT_SKIP),
            ("Играть снова", TEXT_PLAY_AGAIN),
        ]:
            box = find_phrase_box(phrase, words)
            if box:
                print(f"[MATCH] {label}: найдено в {box}, центр={box_center(box)}")
    finally:
        reader.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Бот для игрового цикла по OCR экрана (DirectInput)."
    )
    parser.add_argument(
        "--select-region",
        action="store_true",
        help="Выбрать область экрана мышкой и вывести CAPTURE_REGION.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Тестовый режим без реальных нажатий клавиш и кликов.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Показывать окно отладки с распознанным текстом и текущим этапом.",
    )
    parser.add_argument(
        "--image",
        type=str,
        default=None,
        help="Проверить распознавание и поиск триггеров на готовой картинке.",
    )
    return parser.parse_args()


def main() -> None:
    enable_dpi_awareness()
    args = parse_args()

    if args.select_region:
        select_region_interactively()
    elif args.image:
        test_single_image(args.image)
    else:
        runner = MatchBotRunner(dry_run=args.dry_run, debug=args.debug)
        runner.run_live()


if __name__ == "__main__":
    main()
