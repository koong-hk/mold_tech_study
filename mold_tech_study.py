# Backup 261114 2210

import base64
import calendar
import hashlib
import hmac
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
import json
import os
import re
import time
from urllib.parse import quote_plus
import pandas as pd
import streamlit as st
import gspread
from google.oauth2.service_account import Credentials
from PIL import Image
import io
import uuid
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials as OAuthCredentials


# -----------------------------------------------------------------------------
# 1. 페이지 설정
# -----------------------------------------------------------------------------
st.set_page_config(page_title="금형기술사 학습 시스템", layout="wide")

# -----------------------------------------------------------------------------
# 2. 파일 경로 및 절대경로 설정
# -----------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NOTES_FILE = os.path.join(BASE_DIR, "notes.json")
USER_DATA_FILE = os.path.join(BASE_DIR, "user_study_data.json")

NOTE_CATEGORIES = ("사출금형", "프레스금형", "다이캐스팅", "재료/열처리", "가공/정밀측정", "기타기술")

# -----------------------------------------------------------------------------
# 헬퍼 함수: 마크다운 자동 변환 및 수식 보정
# -----------------------------------------------------------------------------
def format_to_markdown(text: str) -> str:
    """텍스트를 마크다운으로 깔끔하게 정돈하는 함수."""
    if not text:
        return ""

    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = re.sub(r'-\s+-\s+', '- ', text)
    text = re.sub(r'(?:###\s*){2,}', '### ', text)
    text = re.sub(r'(?:##\s*){2,}', '#### ', text)
    text = re.sub(r'(?:📌\s*){2,}', '📌 ', text)
    text = re.sub(r'(?:###\s*📌\s*){2,}', '### 📌 ', text)

    lines = text.split('\n')
    cleaned_lines = []
    is_after_header = False

    for line in lines:
        line_clean_gt = re.sub(r'^\s*>\s*', '', line)
        stripped = line_clean_gt.strip()
        
        if not stripped:
            cleaned_lines.append("")
            is_after_header = False
            continue

        if stripped.startswith("---") or stripped.startswith("===") or stripped.startswith("|"):
            cleaned_lines.append(stripped)
            is_after_header = False
            continue

        if re.match(r'^(#+|\*|-|\+|\d+\.)\s', stripped):
            # 기존 ##로 시작하는 줄이 있다면 ####로 변경하여 저장
            if stripped.startswith('## '):
                stripped = stripped.replace('## ', '#### ', 1)
        
            is_after_header = stripped.startswith('#')
            cleaned_lines.append(stripped)
            continue


        if re.match(r'^\d+\.\s+[^\n]+', stripped) and len(stripped) < 40:
            cleaned_lines.append(f"##### {stripped}")
            is_after_header = True
            continue

        if stripped.endswith(":") and len(stripped) < 25:
            cleaned_lines.append(f"**{stripped}**")
            is_after_header = True
            continue

        if is_after_header:
            if ":" in stripped and not stripped.startswith("-"):
                parts = stripped.split(":", 1)
                if len(parts[0].strip()) < 20:
                    cleaned_lines.append(f"&nbsp;&nbsp;&nbsp;&nbsp;- **{parts[0].strip()}:** {parts[1].strip()}")
                else:
                    cleaned_lines.append(f"&nbsp;&nbsp;&nbsp;&nbsp;{stripped}")
            else:
                cleaned_lines.append(f"&nbsp;&nbsp;&nbsp;&nbsp;{stripped}")
            is_after_header = False
            continue

        if ":" in stripped and not stripped.startswith("http") and not stripped.startswith(("-", "*", "###", "##")):
            parts = stripped.split(":", 1)
            if len(parts[0].strip()) < 20 and not parts[0].strip().startswith("-"):
                cleaned_lines.append(f"- **{parts[0].strip()}:** {parts[1].strip()}")
                is_after_header = False
                continue

        cleaned_lines.append(stripped)
        is_after_header = False

    result = "\n".join(cleaned_lines)
    return re.sub(r'\n{3,}', '\n\n', result).strip()

def format_readable_text(text: str) -> str:
    """노트 본문의 LaTeX 수식 및 텍스트 가독성 자동 보정"""
    if not text or not str(text).strip():
        return "*작성된 내용이 없습니다.*"
    
    text_str = str(text)
    
    def replace_bracket_math(match):
        formula = match.group(1).strip()
        formula_clean = re.sub(r'_\{([a-zA-Z0-9_\-]+)\}', r'_{\\text{\1}}', formula)
        return f"\n\n$$\n{formula_clean}\n$$\n\n"

    text_str = re.sub(r'\(([^)]*?=[^)]*?\\[a-zA-Z]+[^)]*?)\)', replace_bracket_math, text_str)
    
    def clean_latex_block(match):
        formula = match.group(1)
        formula_clean = re.sub(r'_\{([a-zA-Z0-9_\-]+)\}', r'_{\\text{\1}}', formula)
        return f"\n$$\n{formula_clean}\n$$\n"

    return re.sub(r'\$\$(.*?)\$\$', clean_latex_block, text_str, flags=re.DOTALL)

def render_formatted_content(text: str):
    """서식 적용 공통 렌더링"""
    st.markdown(
        f"""
        <div class="custom-markdown-box">
            {format_readable_text(text)}
        </div>
        """,
        unsafe_allow_html=True
    )

# -----------------------------------------------------------------------------
# 3. Google Sheets 연동 및 데이터 입출력 함수 (안전성 보장)
# -----------------------------------------------------------------------------
@st.cache_resource
def get_gspread_client():
    """gspread 클라이언트 인증"""
    try:
        scope = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive"
        ]
        creds_dict = dict(st.secrets["gcp_service_account"])
        if "private_key" in creds_dict:
            creds_dict["private_key"] = creds_dict["private_key"].replace("\\n", "\n")

        credentials = Credentials.from_service_account_info(
            creds_dict,
            scopes=scope
        )
        return gspread.authorize(credentials)
    except Exception as e:
        return None

def render_card_audio(title, narration, selected_cards):
    """Read individual or selected cards in order, using a single speech queue."""
    import streamlit.components.v1 as components

    payload = json.dumps({
        "current": [{"title": title, "text": narration}],
        "selected": [
            {"title": card_title, "text": card_narration}
            for card_title, card_narration in selected_cards
        ],
    }).replace("<", "\\u003c")
    components.html(r"""
        <style>
          body { margin: 0; font-family: system-ui, sans-serif; }
          .controls { display: flex; flex-wrap: wrap; gap: 8px; }
          button { border: 1px solid #64748b; border-radius: 8px; padding: 9px 12px;
                   background: #fff; color: #1e293b; font: inherit; cursor: pointer; }
          #selected { background: #12625d; color: white; border-color: #12625d; }
          button:disabled { opacity: .45; cursor: default; }
          button:focus-visible { outline: 2px solid #0e7490; outline-offset: 2px; }
          #status { display: block; font-size: 14px; color: #64748b; margin-top: 7px;
                    overflow-wrap: anywhere; max-height: 46px; overflow-y: auto; }
          @media (prefers-color-scheme: dark) { #status { color: #94a3b8; } }
        </style>
        <div class="controls">
          <button id="selected" type="button">▶ 선택 카드 연속 재생</button>
          <button id="single" type="button">▶ 현재 카드 듣기</button>
          <button id="stop" type="button" disabled>■ 정지</button>
        </div>
        <span id="status" role="status" aria-live="polite"></span>
        <script>
          const data = __AUDIO_PAYLOAD__;
          const speech = window.speechSynthesis;
          const status = document.getElementById("status");
          const stop = document.getElementById("stop");
          const selected = document.getElementById("selected");
          selected.disabled = !data.selected.length;
          selected.textContent = "▶ 선택 카드 연속 재생 (" + data.selected.length + "장)";
          let runId = 0;
          let active = null;

          // Short utterances reduce failures with long Korean technical passages.
          function splitText(text) {
            let remaining = String(text || "").trim().replace(/\s+/g, " ");
            const parts = [];
            while (remaining.length > 180) {
              const sample = remaining.slice(0, 180);
              const boundary = Math.max(sample.lastIndexOf(". "), sample.lastIndexOf("! "),
                                        sample.lastIndexOf("? "), sample.lastIndexOf("。"),
                                        sample.lastIndexOf(" "), 0);
              const cut = boundary >= 60 ? boundary + 1 : 180;
              parts.push(remaining.slice(0, cut).trim());
              remaining = remaining.slice(cut).trim();
            }
            if (remaining) parts.push(remaining);
            return parts;
          }

          function cancelPlayback(message = "") {
            ++runId;
            if (speech) speech.cancel();
            active = null;
            stop.disabled = true;
            status.textContent = message;
          }

          function play(cards) {
            if (!cards.length) return;
            if (!speech || !window.SpeechSynthesisUtterance) {
              status.textContent = "이 브라우저에서 음성 재생을 지원하지 않습니다.";
              return;
            }
            cancelPlayback();
            const token = runId;
            const queue = cards.flatMap((card, i) =>
              splitText(card.title + ". " + (card.text || "")).map(text =>
                ({ text, index: i, title: card.title })));
            if (!queue.length) return;
            const voice = speech.getVoices().find(v => /^ko(?:[-_]|$)/i.test(v.lang));
            stop.disabled = false;
            let position = 0;
            function next() {
              if (token !== runId) return;
              if (position >= queue.length) {
                active = null;
                stop.disabled = true;
                status.textContent = "재생 완료 · " + cards.length + "장";
                return;
              }
              const item = queue[position++];
              status.textContent = "재생 중 " + (item.index + 1) + "/" + cards.length + " · " + item.title;
              const utterance = new SpeechSynthesisUtterance(item.text);
              utterance.lang = "ko-KR";
              if (voice) utterance.voice = voice;
              utterance.rate = 0.92;
              active = utterance;
              utterance.onend = () => { if (token === runId) next(); };
              utterance.onerror = event => {
                if (token !== runId) return;
                cancelPlayback(["canceled", "interrupted"].includes(event.error)
                  ? "재생이 중단되었습니다."
                  : "재생할 수 없습니다. 기기의 한국어 음성 설정을 확인하세요.");
              };
              speech.speak(utterance);
            }
            next();
          }
          selected.onclick = () => play(data.selected);
          document.getElementById("single").onclick = () => play(data.current);
          stop.onclick = () => cancelPlayback("재생 정지");
          window.addEventListener("pagehide", () => cancelPlayback());
        </script>
    """.replace("__AUDIO_PAYLOAD__", payload), height=145)


def render_daily_cards():
    import hmac

    st.title("데일리 암기카드")
    try:
        client = get_gspread_client()
        if client is None:
            raise RuntimeError()
        sheet = client.open(st.secrets["sheets"]["notes_sheet"]).worksheet("데일리암기카드")
        rows = sheet.get_all_values()[1:]
    except Exception:
        st.error("암기카드 Google Sheets에 연결할 수 없습니다.")
        return

    cards = {}
    for row_number, row in enumerate(rows, start=2):
        if len(row) >= 7 and row[0]:
            cards.setdefault(row[0], (row_number, row[:7]))
    if not cards:
        st.info("저장된 암기카드가 없습니다.")
        return

    query = st.text_input("암기카드 검색", placeholder="제목, 키워드, 날짜").strip().casefold().split()
    categories = sorted({row[3] for _, row in cards.values()})
    category = st.selectbox("분야", ["전체", *categories])
    matches = [
        card_id for card_id, (_, row) in cards.items()
        if (category == "전체" or row[3] == category)
        and all(term in " ".join(row[1:]).casefold() for term in query)
    ]
    if not matches:
        st.info("검색 조건에 맞는 카드가 없습니다.")
        return

    def card_label(card_id):
        _, date, time, category, title, _, _ = cards[card_id][1]
        return f"{date} {time} · {category} · {title}"

    matches.sort(key=lambda card_id: tuple(cards[card_id][1][1:3]), reverse=True)

    def selection_key(card_id):
        return f"daily_card_selected_{card_id}"

    def set_selection(checked):
        for match_id in matches:
            st.session_state[selection_key(match_id)] = checked

    selected_ids = []
    with st.expander(f"암기카드 목록 · {len(matches)}장", expanded=True):
        select_col, clear_col = st.columns(2)
        select_col.button("전체 선택", key="daily_card_select_all",
                          on_click=set_selection, args=(True,), use_container_width=True)
        clear_col.button("선택 해제", key="daily_card_clear_all",
                         on_click=set_selection, args=(False,), use_container_width=True)
        st.caption("현재 검색·분야 필터에 해당하는 카드 목록입니다.")
        with st.container(height=min(440, max(90, len(matches) * 46 + 16)), border=True):
            for match_id in matches:
                if st.checkbox(card_label(match_id), key=selection_key(match_id)):
                    selected_ids.append(match_id)

    st.caption(f"연속 재생 선택: {len(selected_ids)} / {len(matches)}장 · 목록 순서대로 재생")
    card_id = st.selectbox("상세 보기 및 편집할 카드", matches, format_func=card_label,
                           key="daily_card_detail")
    row_number, original = cards[card_id]
    _, _, _, category, title, summary, narration = original
    render_card_audio(title, narration, [
        (cards[match_id][1][4], cards[match_id][1][6])
        for match_id in selected_ids
    ])
    st.subheader(title)
    st.markdown(summary)

    with st.expander("암기카드 편집"):
        password = str(st.secrets.get("chat_study_password", ""))
        if not password:
            st.info("편집을 사용하려면 Streamlit Secrets에 chat_study_password를 설정하세요.")
            return
        with st.form(f"daily_card_edit_{card_id}"):
            new_category = st.text_input("분야", category, max_chars=100)
            new_title = st.text_input("제목", title, max_chars=200)
            new_summary = st.text_area("요약 (마크다운)", summary, max_chars=12000, height=250)
            new_narration = st.text_area("읽어줄 내용", narration, max_chars=3000)
            entered = st.text_input("편집 비밀번호", type="password")
            submitted = st.form_submit_button("변경 저장")
        if not submitted:
            return
        if not hmac.compare_digest(entered.encode("utf-8"), password.encode("utf-8")):
            st.error("비밀번호가 맞지 않습니다.")
            return
        values = [value.strip() for value in (new_category, new_title, new_summary, new_narration)]
        if not all(values):
            st.error("분야, 제목, 요약, 읽어줄 내용을 모두 입력하세요.")
            return
        try:
            if sheet.row_values(row_number)[:7] != original:
                st.warning("카드가 변경되었습니다. 새로고침 후 다시 편집하세요.")
                return
            sheet.update(range_name=f"D{row_number}:G{row_number}", values=[values], raw=True)
        except Exception:
            st.error("카드 변경을 저장할 수 없습니다.")
            return
        st.rerun()


FLASHCARD_HEADING = re.compile(r"(?:(?:데일리|일일|오늘의?)\s*)?암기\s*카드(?:\s|[:：(\-–—]|$)")
PROBLEM_HEADING = re.compile(
    r"^(?:예상\s*)?(?:문제\s*\d+|제\s*\d+\s*(?:번|문제)|"
    r"\d+\s*(?:번\s*(?:문제)?|[.)：:\-–—]\s*(?:예상\s*문제|사출|프레스|다이\s*캐스팅))|"
    r"(?:사출(?:성형|금형)?|프레스(?:금형)?|다이\s*캐스팅)\s*(?:문제|[:：\-–—]|$))",
    re.IGNORECASE,
)


ANSWER_HEADING = re.compile(
    r"^(?:\d+[.)]\s*)?(?:(?:15\s*줄|압축형|예시|기술사|문제별)\s*)*"
    r"(?:모범\s*답안|해설|정답|답안)(?=\W|\d|$)"
)
PROBLEM_NUMBER = re.compile(
    r"^(?:(?:예상\s*)?문제\s*(\d+)|제\s*(\d+)\s*(?:번|문제)|"
    r"(\d+)\s*(?:번|[.)：:\-–—]))"
)
SUBJECT = re.compile(r"사출|프레스|다이\s*캐스팅")


def split_daily_problems(text):
    """저장된 마크다운에서 문제와 모범답안을 짝짓고 암기카드를 제외한다."""
    sections = []
    lines = []
    card_level = None
    fence = None

    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker or fence:
            if marker:
                token, suffix = marker.groups()
                if fence is None:
                    fence = token
                elif token.startswith(fence) and not suffix.strip():
                    fence = None
            if card_level is None:
                lines.append((line, "", 0, False))
            continue

        stripped = line.strip()
        heading = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        level = len(heading[1]) if heading else 0
        title = (heading[2] if heading else stripped).strip("*_ #")
        title = re.sub(r"^[^\w가-힣]+\s*", "", title)
        title = re.sub(r"^\d+[.)]\s*(?=(?:데일리|일일|암기))", "", title)
        if FLASHCARD_HEADING.match(title) and (
            heading or stripped.startswith(("**", "__")) or len(title) <= 45
        ):
            if card_level is None:
                card_level = level
            continue

        is_problem = bool(PROBLEM_HEADING.match(title))
        if card_level is not None:
            if is_problem and (not card_level or 0 < level <= card_level):
                card_level = None
            else:
                continue
        lines.append((line, title, level, is_problem))

    def collect(entries):
        return "\n".join(line for line, _, _, _ in entries).strip()

    # 문제 목록 뒤에 붙는 공동 답안 섹션과 문제별 인라인 답안을 모두 처리한다.
    current = []
    problem_level = None
    for index, entry in enumerate(lines):
        _, title, level, is_problem = entry
        is_answer = bool(ANSWER_HEADING.match(title))
        if is_answer and not numbered_answer_heading(title, level) and sections and any(
            (candidate_is_problem or numbered_answer_heading(candidate_title, candidate_level))
            and (not level or not candidate_level or candidate_level >= level)
            for _, candidate_title, candidate_level, candidate_is_problem in lines[index + 1:]
        ):
            sections.append(current)
            return pair_daily_answers(sections, lines[index + 1:], collect)
        if is_answer and numbered_answer_heading(title, level) and sections:
            number, _ = daily_problem_identity(title)
            first_title = next((part[1] for part in sections[0] if part[3]), "")
            first_number, _ = daily_problem_identity(first_title)
            if number == (first_number or 1):
                sections.append(current)
                return pair_daily_answers(sections, lines[index:], collect)
        if is_problem and (problem_level is None or level == problem_level):
            if problem_level is not None:
                sections.append(current)
                current = []
            problem_level = level
        current.append(entry)

    if collect(current):
        sections.append(current)
    return pair_daily_answers(sections, [], collect)


def pair_daily_answers(sections, answer_lines, collect):
    problems = []
    identities = []
    for section in sections:
        title = next((title for _, title, _, is_problem in section if is_problem), "")
        identities.append(daily_problem_identity(title))
        answer_start = next(
            (index for index, (_, title, _, _) in enumerate(section) if ANSWER_HEADING.match(title)),
            len(section),
        )
        question = collect(section[:answer_start])
        answer = collect(section[answer_start:])
        problems.append((question, answer))

    if not answer_lines:
        return problems

    candidates = [
        (index, level, daily_problem_identity(title))
        for index, (_, title, level, is_problem) in enumerate(answer_lines)
        if is_problem or numbered_answer_heading(title, level)
    ]
    if not candidates:
        return problems
    heading_level = min(level for _, level, _ in candidates)
    markers = [(index, identity) for index, level, identity in candidates if level == heading_level]
    for position, (start, (number, subject)) in enumerate(markers):
        end = markers[position + 1][0] if position + 1 < len(markers) else len(answer_lines)
        matches = [
            index for index, (question_number, question_subject) in enumerate(identities)
            if (number is not None and question_number == number)
            or (subject and question_subject == subject and (number is None or question_number is None))
        ]
        if not matches and number is not None and 1 <= number <= len(problems):
            matches = [number - 1] if identities[number - 1][0] is None else []
        if len(matches) == 1:
            index = matches[0]
            question, answer = problems[index]
            problems[index] = (question, "\n\n".join(filter(None, (answer, collect(answer_lines[start:end])))))
    return problems


def numbered_answer_heading(title, level):
    return bool(
        re.match(r"^(?:모범\s*답안|해설|답안)\s*[:：]?\s*(?:문제\s*)?\d+", title)
        or (level and re.match(r"^\d+\s*번", title))
    )


def daily_problem_identity(title):
    title = re.sub(r"^(?:모범\s*답안|해설|답안)\s*[:：\-–—]?\s*(?=\d)", "문제 ", title)
    title = re.sub(r"^(?:모범\s*답안|해설|답안)\s*[:：\-–—]?\s*", "", title)
    number = PROBLEM_NUMBER.match(title)
    subject = SUBJECT.search(title)
    return (
        int(next(value for value in number.groups() if value is not None)) if number else None,
        re.sub(r"\s+", "", subject[0]) if subject else None,
    )


DAILY_AI_SHEET = "일일예상문제_AI답안"


def render_daily_ai_answer(workbook, day, question, key):
    answer_id = hashlib.sha256(f"{day}\n{question}".encode("utf-8")).hexdigest()
    try:
        sheet = workbook.worksheet(DAILY_AI_SHEET)
        cell = sheet.find(answer_id, in_column=1)
        saved = (sheet.cell(cell.row, 2).value or "") if cell else ""
    except gspread.WorksheetNotFound:
        sheet, cell, saved = None, None, ""
    except Exception:
        st.error("AI 답안을 불러올 수 없습니다.")
        return

    if saved:
        st.markdown(saved)
    else:
        st.caption("저장된 AI 답안이 없습니다.")
    password = str(st.secrets.get("chat_study_password", ""))
    if not password:
        st.caption("AI 답안을 저장하려면 chat_study_password 설정이 필요합니다.")
        return

    with st.expander("AI 답안 편집"):
        version = hashlib.sha256(saved.encode("utf-8")).hexdigest()[:16]
        with st.form(f"daily_ai_form_{key}_{version}"):
            draft = st.text_area("AI 답안 (마크다운)", saved, height=260, max_chars=45000)
            unlocked = st.session_state.get("chat_study_unlocked", False)
            entered = "" if unlocked else st.text_input("편집 비밀번호", type="password")
            submitted = st.form_submit_button("AI 답안 저장")
        if not submitted:
            return
        if not unlocked and not hmac.compare_digest(entered.encode("utf-8"), password.encode("utf-8")):
            st.error("비밀번호가 맞지 않습니다.")
            return
        if not draft.strip():
            st.error("저장할 AI 답안을 입력하세요.")
            return

        try:
            if sheet is None:
                try:
                    sheet = workbook.add_worksheet(DAILY_AI_SHEET, rows=100, cols=2)
                except gspread.APIError:
                    sheet = workbook.worksheet(DAILY_AI_SHEET)
            current = sheet.find(answer_id, in_column=1)
            latest = (sheet.cell(current.row, 2).value or "") if current else ""
            if latest != saved:
                st.warning("다른 곳에서 AI 답안이 수정되었습니다. 최신 답안을 다시 열어 확인하세요.")
                return
            if current:
                sheet.update(values=[[draft]], range_name=f"B{current.row}", raw=True)
            else:
                sheet.append_row([answer_id, draft], value_input_option="RAW", table_range="A:B")
        except Exception:
            st.error("AI 답안을 저장할 수 없습니다.")
            return
        st.session_state[f"daily_ai_saved_{key}"] = True
        st.rerun()


def render_daily_problem(workbook, day, index, question, answer):
    key = f"{day}_{index}"
    draft_key = f"daily_draft_{key}"
    input_key = f"daily_input_{key}"

    def keep_draft():
        st.session_state[draft_key] = st.session_state[input_key]

    def toggle_button(section, label, hide_label):
        state_key = f"daily_{section}_visible_{key}"
        visible = st.session_state.get(state_key, False)

        def toggle():
            st.session_state[state_key] = not st.session_state.get(state_key, False)

        st.button(hide_label if visible else label, key=f"daily_{section}_button_{key}", on_click=toggle)
        return visible

    st.markdown(question)
    if toggle_button("note", "풀이 노트 작성", "풀이 노트 접기"):
        if input_key not in st.session_state:
            st.session_state[input_key] = st.session_state.get(draft_key, "")
        st.text_area(
            "풀이 노트",
            key=input_key,
            height=200,
            placeholder="모범답안을 열기 전에 직접 풀어보세요.",
            on_change=keep_draft,
        )

    model_column, ai_column = st.columns(2)
    with model_column:
        show_model = toggle_button("answer", "모범답안 보기", "모범답안 숨기기")
    with ai_column:
        show_ai = toggle_button("ai", "AI 답안", "AI 답안 숨기기")
    if show_model:
        if answer:
            st.markdown(answer)
        else:
            st.caption("이 문제에 연결된 모범답안이 없습니다.")
    if show_ai:
        st.subheader("AI 답안")
        if st.session_state.pop(f"daily_ai_saved_{key}", False):
            st.success("AI 답안을 저장했습니다.")
        render_daily_ai_answer(workbook, day, question, key)


def render_chat_study():
    st.title("금형기술사 예상문제")
    daily_tab, records_tab = st.tabs(["일일 예상문제", "채팅 학습 기록"])
    try:
        client = get_gspread_client()
        if client is None:
            raise RuntimeError()
        workbook = client.open(st.secrets["sheets"]["notes_sheet"])
    except Exception:
        st.error("학습노트 Google Sheets에 연결할 수 없습니다.")
        return

    with daily_tab:
        try:
            rows = workbook.worksheet("일일예상문제").get_all_values()[1:]
        except Exception:
            st.error("일일 예상문제를 불러올 수 없습니다.")
        else:
            issues = {}
            for row in rows:
                if len(row) >= 2 and row[0] and row[1]:
                    problems = issues.setdefault(row[0], [])
                    for problem in split_daily_problems(row[1]):
                        if problem not in problems:
                            problems.append(problem)
            issues = {day: problems for day, problems in issues.items() if problems}
            if issues:
                date = st.selectbox("알림 날짜 (한국시간)", sorted(issues, reverse=True))
                problems = issues[date]
                tabs = st.tabs([f"문제 {index}" for index in range(1, len(problems) + 1)])
                for index, (tab, (question, answer)) in enumerate(zip(tabs, problems), start=1):
                    with tab:
                        render_daily_problem(workbook, date, index, question, answer)
            else:
                st.info("저장된 예상문제가 없습니다.")

    with records_tab:
        import hmac

        password = str(st.secrets.get("chat_study_password", ""))
        if not password:
            st.info("채팅 학습 기록을 열려면 Streamlit Secrets에 chat_study_password를 설정하세요.")
            return
        if not st.session_state.get("chat_study_unlocked"):
            with st.form("chat_study_unlock"):
                entered = st.text_input("학습 기록 비밀번호", type="password")
                submitted = st.form_submit_button("열기")
            if submitted:
                if hmac.compare_digest(entered.encode("utf-8"), password.encode("utf-8")):
                    st.session_state.chat_study_unlocked = True
                    st.rerun()
                st.error("비밀번호가 맞지 않습니다.")
            return
        if st.button("학습 기록 잠그기"):
            st.session_state.pop("chat_study_unlocked", None)
            st.rerun()
        try:
            rows = workbook.worksheet("채팅학습기록").get_all_values()[1:]
        except Exception:
            st.error("채팅 학습 기록을 불러올 수 없습니다.")
            return
        records = {row[0]: row[1:5] for row in rows if len(row) >= 5 and row[0]}
        if not records:
            st.info("저장된 채팅 학습 기록이 없습니다.")
            return
        by_date = {}
        for date, question, answer, feedback in reversed(list(records.values())):
            by_date.setdefault(date, []).append((question, answer, feedback))
        selected_date = st.selectbox("학습 날짜", sorted(by_date, reverse=True))
        problems = by_date[selected_date]
        tabs = st.tabs([f"문제 {index}" for index in range(1, len(problems) + 1)])
        for tab, (question, answer, feedback) in zip(tabs, problems):
            with tab:
                st.markdown("**문제**")
                st.markdown(question)
                st.markdown("**내 답안**")
                st.markdown(answer)
                st.markdown("**피드백**")
                st.markdown(feedback)


def get_kst_today():
    """KST 기준 오늘 날짜"""
    kst = timezone(timedelta(hours=9))
    return datetime.now(kst).date()

def load_notes():
    """학습노트 데이터 로드"""
    try:
        gc = get_gspread_client()
        if gc and "sheets" in st.secrets:
            sheet_name = st.secrets["sheets"]["notes_sheet"]
            sh = gc.open(sheet_name).sheet1
            rows = sh.get_all_values()
            
            notes = []
            for row in rows:
                if len(row) >= 2 and row[1]:
                    try:
                        note_item = json.loads(row[1])
                        if isinstance(note_item, dict):
                            notes.append(note_item)
                    except Exception:
                        pass
            if notes or rows == []:
                return notes
    except Exception as e:
        st.warning(f"구글 시트 노트 로드 실패 (로컬 데이터로 대체합니다): {e}")

    if os.path.exists(NOTES_FILE):
        try:
            with open(NOTES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception:
            return []
    return []

def save_notes(notes):
    """원격 저장 성공 시에만 완료. 기존 시트를 먼저 지우지 않는다."""
    try:
        gc = get_gspread_client()
        if not gc or "sheets" not in st.secrets:
            raise RuntimeError("Google Sheets 인증/설정이 없습니다.")
        sh = gc.open(st.secrets["sheets"]["notes_sheet"]).sheet1
        rows = []
        for note in notes:
            payload = json.dumps(note, ensure_ascii=False)
            if len(payload) > 45000:
                raise ValueError(f"노트 '{note.get('title', '')}' 용량 초과: 기존 이미지를 먼저 Drive로 이전하세요.")
            rows.append([str(note.get("id", "")), payload])
        # 쓰기 성공 전에 기존 데이터 삭제 금지. 행별 갱신 후 남은 행만 정리.
        if rows:
            sh.update(range_name=f"A1:B{len(rows)}", values=rows)
        existing = len(sh.col_values(1))
        if existing > len(rows):
            sh.batch_clear([f"A{len(rows)+1}:B{existing}"])
        _atomic_local_json(NOTES_FILE, notes)
        return True
    except Exception as e:
        st.error(f"학습노트 저장 실패: {e}")
        return False


def _atomic_local_json(path, value):
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def load_user_data():
    """기출문제 학습 데이터 로드"""
    try:
        gc = get_gspread_client()
        if gc and "sheets" in st.secrets:
            sheet_name = st.secrets["sheets"]["study_data_sheet"]
            sh = gc.open(sheet_name).sheet1
            rows = sh.get_all_values()
            data = {}
            for row in rows:
                if len(row) >= 2 and row[0] and row[1]:
                    try:
                        if row[0] == "_d_day_target":
                            data["_d_day_target"] = row[1]
                        else:
                            data[row[0]] = json.loads(row[1])
                    except Exception:
                        pass
            if data:
                return data
    except Exception as e:
        st.warning(f"구글 시트 기출 데이터 로드 실패: {e}")

    if os.path.exists(USER_DATA_FILE):
        try:
            with open(USER_DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}

def save_user_data(data):
    """이미지 데이터가 잘리는 저장을 거부한다."""
    try:
        gc = get_gspread_client()
        if not gc or "sheets" not in st.secrets:
            raise RuntimeError("Google Sheets 인증/설정이 없습니다.")
        sh = gc.open(st.secrets["sheets"]["study_data_sheet"]).sheet1
        rows = []
        for key, value in data.items():
            payload = str(value) if key == "_d_day_target" else json.dumps(value, ensure_ascii=False)
            if len(payload) > 45000:
                raise ValueError(f"문제 '{str(key)[:40]}' 저장 용량 초과. 기존 이미지를 Drive로 이전하세요.")
            rows.append([str(key), payload])
        if rows:
            sh.update(range_name=f"A1:B{len(rows)}", values=rows)
        existing = len(sh.col_values(1))
        if existing > len(rows):
            sh.batch_clear([f"A{len(rows)+1}:B{existing}"])
        _atomic_local_json(USER_DATA_FILE, data)
        return True
    except Exception as e:
        st.error(f"기출문제 데이터 저장 실패: {e}")
        return False


def get_drive_session():
    """Google Sheets와 분리된 사용자 OAuth 인증으로 Drive 접근.

    Streamlit Secrets의 refresh_token으로 액세스 토큰을 갱신한다.
    서비스 계정 인증은 Google Sheets에서만 사용한다.
    """
    try:
        cfg = st.secrets["drive_oauth"]
    except FileNotFoundError as exc:
        raise RuntimeError("이 앱의 Streamlit Secrets를 읽을 수 없습니다. 앱의 Settings → Secrets에서 설정을 저장하세요.") from exc
    except KeyError as exc:
        raise RuntimeError("Streamlit Secrets에서 [drive_oauth] 섹션을 찾을 수 없습니다. 섹션 이름과 저장한 앱을 확인하세요.") from exc

    if not isinstance(cfg, Mapping):
        raise RuntimeError("Streamlit Secrets의 drive_oauth를 [drive_oauth] TOML 섹션으로 작성하세요.")

    required_keys = ("client_id", "client_secret", "refresh_token")
    missing_keys = [key for key in required_keys if key not in cfg]
    invalid_keys = [
        key for key in required_keys
        if key in cfg and (not isinstance(cfg[key], str) or not cfg[key].strip())
    ]
    problems = []
    if missing_keys:
        problems.append(f"누락된 항목: {', '.join(missing_keys)}")
    if invalid_keys:
        problems.append(f"값이 비어 있거나 문자열이 아닌 항목: {', '.join(invalid_keys)}")
    if problems:
        raise RuntimeError("Streamlit Secrets의 [drive_oauth] 설정을 확인하세요. " + " / ".join(problems))

    client_id, client_secret, refresh_token = (cfg[key].strip() for key in required_keys)

    creds = OAuthCredentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/drive"],
    )
    try:
        creds.refresh(Request())
    except RefreshError as exc:
        response = exc.args[1] if len(exc.args) > 1 else None
        if isinstance(response, dict) and response.get("error") == "invalid_grant":
            raise RuntimeError(
                "Google Drive 갱신 토큰이 만료되었거나 취소되었습니다. "
                "관리자가 기존 OAuth 클라이언트로 Drive 사용 계정을 다시 승인하고 "
                "Streamlit Secrets의 [drive_oauth] refresh_token을 교체해야 합니다."
            ) from exc
        raise RuntimeError(
            "Google Drive 인증을 갱신하지 못했습니다. "
            "Streamlit Secrets의 [drive_oauth] 설정을 확인하세요."
        ) from exc
    return AuthorizedSession(creds)


def get_drive_folder_id():
    try:
        return str(st.secrets["drive"]["folder_id"]).strip()
    except Exception:
        raise RuntimeError('Streamlit Secrets에 [drive] folder_id 설정이 필요합니다.')


IMAGE_FILE_TYPES = {
    "PNG": (".png", "image/png"),
    "JPEG": (".jpg", "image/jpeg"),
    "WEBP": (".webp", "image/webp"),
    "GIF": (".gif", "image/gif"),
}


def original_image_payload(uploaded_file):
    """지원되는 실제 이미지인지 검증하고 원본 바이트를 그대로 반환한다."""
    uploaded_file.seek(0)
    payload = uploaded_file.read()
    with Image.open(io.BytesIO(payload)) as source:
        image_type = IMAGE_FILE_TYPES.get(source.format)
        if not image_type:
            raise ValueError("지원하지 않는 이미지 형식입니다. PNG, JPG, WEBP, GIF를 사용하세요.")
        source.verify()
    extension, mime = image_type
    return payload, extension, mime


def upload_image_to_drive(uploaded_file):
    """리사이즈와 재압축 없이 원본을 저장하고 다운로드한 바이트까지 검증한다."""
    payload, extension, mime = original_image_payload(uploaded_file)
    folder = get_drive_folder_id()
    filename = f"mold_{uuid.uuid4().hex}{extension}"
    meta = {"name": filename, "parents": [folder], "mimeType": mime}
    with get_drive_session() as session:
        resp = session.post("https://www.googleapis.com/upload/drive/v3/files", params={"uploadType":"multipart", "fields":"id,name,size", "supportsAllDrives":"true"},
            files={"metadata": (None, json.dumps(meta), "application/json"), "file": (filename, payload, mime)}, timeout=90)
        if not resp.ok:
            try:
                detail = resp.json().get("error", {})
                message = detail.get("message", resp.text[:500])
                reasons = [e.get("reason", "") for e in detail.get("errors", [])]
                raise RuntimeError(f"Drive 업로드 HTTP {resp.status_code}: {message} ({', '.join(reasons)})")
            except ValueError:
                raise RuntimeError(f"Drive 업로드 HTTP {resp.status_code}: {resp.text[:500]}")
        file_id = resp.json()["id"]
        try:
            restored = _fetch_drive_image(session, file_id)
            if restored != payload:
                raise RuntimeError("업로드된 이미지가 원본과 일치하지 않습니다.")
        except Exception:
            try:
                session.delete(
                    f"https://www.googleapis.com/drive/v3/files/{file_id}",
                    params={"supportsAllDrives": "true"},
                    timeout=20,
                )
            except Exception:
                pass
            raise
    return {"drive_file_id": file_id}


@st.cache_data(ttl=1800, show_spinner=False)
def download_drive_image(file_id):
    with get_drive_session() as session:
        return _fetch_drive_image(session, file_id)


def _fetch_drive_image(session, file_id):
    resp = session.get(
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        params={"alt": "media", "supportsAllDrives": "true"},
        timeout=60,
    )
    resp.raise_for_status()
    return resp.content


def image_bytes_from_item(item):
    if isinstance(item, dict) and item.get("drive_file_id"):
        return download_drive_image(item["drive_file_id"])
    b64 = item.get("image_base64", "") if isinstance(item, dict) else item
    if not b64 or "생략됨" in b64:
        raise ValueError("기존 저장 데이터에 이미지 원본이 없습니다.")
    return base64.b64decode(b64)


def migrate_image_item(item):
    """기존 base64를 Drive로 이전하며 원본은 저장 완료 전까지 유지."""
    if isinstance(item, dict) and item.get("drive_file_id"):
        return item, False
    raw = image_bytes_from_item(item)
    fileobj = io.BytesIO(raw)
    migrated = upload_image_to_drive(fileobj)
    if isinstance(item, dict):
        new_item = {k:v for k,v in item.items() if k != "image_base64"}
        new_item.update(migrated)
    else:
        new_item = migrated
    return new_item, True


def show_stored_image(item, *, max_width=None, download_key=None, image_number=1):
    try:
        image = image_bytes_from_item(item)
        if max_width is None:
            st.image(image, use_container_width=True)
        else:
            with Image.open(io.BytesIO(image)) as source:
                display_width = min(source.width, max_width)
                width, height = source.size
                image_type = IMAGE_FILE_TYPES.get(source.format)
            # 화면 표시 폭만 제한하고 PNG 미리보기로 추가 JPEG 압축을 피한다.
            st.image(image, width=display_width, output_format="PNG")
            if download_key and image_type:
                extension, mime = image_type
                st.download_button(
                    f"⬇️ 원본 다운로드 ({width}×{height})",
                    data=image,
                    file_name=f"image_{image_number}{extension}",
                    mime=mime,
                    key=download_key,
                    help="저장된 이미지 파일을 추가 압축 없이 다운로드합니다."
                )
    except Exception as e:
        st.warning(f"이미지를 불러올 수 없습니다: {e}")



def image_note_images(item):
    """새 그룹 형식과 기존 단일 이미지 자료를 함께 지원한다."""
    if isinstance(item, dict):
        if isinstance(item.get("images"), list) and item["images"]:
            return item["images"]
        if item.get("drive_file_id") or item.get("image_base64"):
            return [{key: item[key] for key in ("drive_file_id", "image_base64") if item.get(key)}]
        return []
    return [item] if item else []


def upload_image_note_batch(files):
    """모든 파일을 업로드하거나 실패한 배치의 새 파일만 정리한다."""
    uploaded = []
    progress = st.progress(0, text="이미지 업로드 중...")
    try:
        for index, file in enumerate(files):
            file.seek(0)
            uploaded.append(upload_image_to_drive(file))
            progress.progress((index + 1) / len(files),
                              text=f"이미지 업로드 {index + 1}/{len(files)}")
    except Exception:
        if uploaded:
            try:
                with get_drive_session() as session:
                    for item in uploaded:
                        try:
                            session.delete(
                                f"https://www.googleapis.com/drive/v3/files/{item['drive_file_id']}",
                                params={"supportsAllDrives": "true"}, timeout=20)
                        except Exception:
                            pass
            except Exception:
                pass
        raise
    finally:
        progress.empty()
    return uploaded


def render_image_note_carousel(images, height=500):
    """고정 높이, 터치 좌우 스와이프 및 이전/다음 버튼을 지원하는 슬라이드."""
    import streamlit.components.v1 as components

    if not images:
        st.caption("등록된 이미지 원본이 없습니다.")
        return

    slides = []
    mime_types = {"JPEG": "image/jpeg", "PNG": "image/png",
                  "WEBP": "image/webp", "GIF": "image/gif"}
    for index, item in enumerate(images, start=1):
        try:
            raw = image_bytes_from_item(item)
            with Image.open(io.BytesIO(raw)) as source:
                mime = mime_types.get(source.format)
                if not mime:
                    buffer = io.BytesIO()
                    source.convert("RGB").save(buffer, format="PNG")
                    raw, mime = buffer.getvalue(), "image/png"
            encoded = base64.b64encode(raw).decode("ascii")
            content = f'<img src="data:{mime};base64,{encoded}" alt="등록 이미지 {index}" draggable="false">'
        except Exception:
            content = '<div class="missing">이미지를 불러올 수 없습니다.</div>'
        slides.append(f'<div class="slide">{content}</div>')

    controls = """
        <div class="controls">
            <button id="prev" type="button" aria-label="이전 이미지">‹</button>
            <span id="count" aria-live="polite"></span>
            <button id="next" type="button" aria-label="다음 이미지">›</button>
        </div>
    """ if len(slides) > 1 else ""
    template = """
    <!doctype html><html lang="ko"><meta charset="utf-8">
    <style>
      * {box-sizing:border-box}
      html,body {height:100%;margin:0;overflow:hidden;color:#26374b;font:14px system-ui,sans-serif}
      .carousel {height:100%;display:flex;flex-direction:column;gap:6px}
      .track {flex:1;min-height:0;display:flex;overflow-x:auto;overflow-y:hidden;
        scroll-snap-type:x mandatory;scroll-behavior:smooth;scrollbar-width:none;
        border:1px solid #8b9bb544;border-radius:8px;background:#f3f5f7}
      .track::-webkit-scrollbar {display:none}
      .slide {flex:0 0 100%;min-width:0;height:100%;scroll-snap-align:start;
        scroll-snap-stop:always;display:flex;align-items:center;justify-content:center}
      .slide img {display:block;width:100%;height:100%;object-fit:contain}
      .missing {padding:12px;text-align:center}
      .controls {height:38px;flex:none;display:flex;align-items:center;justify-content:center;gap:12px}
      .controls button {width:44px;height:36px;border:1px solid #8293a5;border-radius:6px;
        background:#f3f5f7;color:#253b53;font-size:25px;line-height:1;cursor:pointer}
      .controls button:disabled {opacity:.4;cursor:default}
      #count {min-width:64px;text-align:center;font-weight:600;color:#718096}
      @media (prefers-color-scheme:dark) {
        .track {background:#262b33}
        .controls button {background:#303742;color:#f3f5f7}
        #count {color:#aab7c8}
      }
    </style>
    <div class="carousel">
      <div class="track" id="track" tabindex="0" aria-label="등록 이미지 슬라이드">__SLIDES__</div>
      __CONTROLS__
    </div>
    <script>
      const track = document.getElementById("track");
      const total = track.children.length;
      const prev = document.getElementById("prev");
      const next = document.getElementById("next");
      const count = document.getElementById("count");
      let active = 0;
      function sync() {
        active = Math.max(0, Math.min(total - 1, Math.round(track.scrollLeft / Math.max(1, track.clientWidth))));
        if (count) count.textContent = (active + 1) + " / " + total;
        if (prev) prev.disabled = active === 0;
        if (next) next.disabled = active === total - 1;
      }
      function move(delta) {
        const target = Math.max(0, Math.min(total - 1, active + delta));
        track.scrollTo({left: target * track.clientWidth, behavior:"smooth"});
      }
      if (prev) prev.addEventListener("click", () => move(-1));
      if (next) next.addEventListener("click", () => move(1));
      track.addEventListener("scroll", sync, {passive:true});
      track.addEventListener("keydown", e => {
        if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
          e.preventDefault(); move(e.key === "ArrowLeft" ? -1 : 1);
        }
      });
      window.addEventListener("resize", () => {
        track.scrollTo({left:active * track.clientWidth, behavior:"instant"}); sync();
      });
      sync();
    </script></html>
    """
    components.html(template.replace("__SLIDES__", "".join(slides)).replace("__CONTROLS__", controls),
                    height=height, scrolling=False)


def convert_image_to_base64(uploaded_file, max_size=(800, 800), quality=75):
    """
    업로드된 이미지를 800px 이하로 축소 및 JPEG 압축하여 
    Base64 문자열 용량을 구글 시트 셀 한도(50,000자) 이내로 줄이는 함수
    """
    if uploaded_file is None:
        return None
    try:
        img = Image.open(uploaded_file)
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        
        img.thumbnail(max_size, Image.Resampling.LANCZOS)
        
        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=quality, optimize=True)
        
        return base64.b64encode(buffer.getvalue()).decode('utf-8')
    except Exception as e:
        return None


def render_mini_calendar():
    """커스텀 미니 달력 HTML"""
    today = get_kst_today()
    year, month, today_day = today.year, today.month, today.day
    
    cal_obj = calendar.Calendar(firstweekday=calendar.SUNDAY)
    cal = cal_obj.monthdayscalendar(year, month)
    
    html = f"""
    <div style="background-color: #121212; border-radius: 8px; padding: 10px 4px; width: 100%; box-sizing: border-box; margin-bottom: 8px; overflow: hidden;">
        <div style="text-align: center; font-weight: bold; font-size: 0.88rem; margin-bottom: 8px; color: #ffffff;">
            📅 {year}년 {month}월
        </div>
        <table style="width: 100%; table-layout: fixed; border-collapse: collapse; text-align: center; font-size: 0.75rem; margin: 0; padding: 0;">
            <thead>
                <tr style="font-weight: 600; border-bottom: 1px solid #333333;">
                    <th style="width: 14.285%; color: #ff7979; padding: 4px 0;">일</th>
                    <th style="width: 14.285%; color: #ffffff; padding: 4px 0;">월</th>
                    <th style="width: 14.285%; color: #ffffff; padding: 4px 0;">화</th>
                    <th style="width: 14.285%; color: #ffffff; padding: 4px 0;">수</th>
                    <th style="width: 14.285%; color: #ffffff; padding: 4px 0;">목</th>
                    <th style="width: 14.285%; color: #ffffff; padding: 4px 0;">금</th>
                    <th style="width: 14.285%; color: #64b5f6; padding: 4px 0;">토</th>
                </tr>
            </thead>
            <tbody>
    """
    for week in cal:
        html += "<tr style='height: 26px;'>"
        for idx, day in enumerate(week):
            if day == 0:
                html += "<td style='width: 14.285%; padding: 2px 0;'></td>"
            elif day == today_day:
                html += f"""<td style='width: 14.285%; padding: 2px 0; text-align: center;'>
                    <span style='background-color: #ff4b4b; color: #ffffff; border-radius: 50%; width: 20px; height: 20px; line-height: 20px; display: inline-block; font-weight: bold; font-size: 0.72rem; margin: 0 auto;'>{day}</span>
                </td>"""
            else:
                color_style = "color: #ff7979;" if idx == 0 else ("color: #64b5f6;" if idx == 6 else "color: #ffffff;")
                html += f"<td style='width: 14.285%; padding: 2px 0; {color_style}'>{day}</td>"
        html += "</tr>"
    html += "</tbody></table></div>"
    return html

# -----------------------------------------------------------------------------
# 4. 세션 상태 초기화
# -----------------------------------------------------------------------------
if "user_data" not in st.session_state or not isinstance(st.session_state.user_data, dict):
    loaded_data = load_user_data()
    st.session_state["user_data"] = loaded_data if isinstance(loaded_data, dict) else {}

if not isinstance(st.session_state.get("user_data"), dict):
    st.session_state["user_data"] = {}

if "main_mode" not in st.session_state:
    st.session_state.main_mode = "exam"

if "notes" not in st.session_state:
    st.session_state.notes = load_notes()

if "d_day_target" not in st.session_state:
    user_data_dict = st.session_state.get("user_data", {})
    st.session_state.d_day_target = user_data_dict.get("_d_day_target", None)

if "show_d_day_picker" not in st.session_state:
    st.session_state.show_d_day_picker = False

if "show_detail" not in st.session_state:
    st.session_state.show_detail = False

if "current_q" not in st.session_state:
    st.session_state.current_q = None

# -----------------------------------------------------------------------------
# 5. 정제된 CSS 스타일 적용
# -----------------------------------------------------------------------------
st.markdown("""
    <style>
        .block-container {
            padding-top: 2.0rem !important;
            padding-bottom: 1.5rem !important;
        }
        div[data-testid="stMarkdownContainer"] h1 {
            font-size: 1.4rem !important;
            margin-top: 0px !important;
            margin-bottom: 0.8rem !important;
        }
        section[data-testid="stSidebar"] {
            width: 280px !important;
        }
        section[data-testid="stSidebar"] div.stButton > button {
            width: 100% !important;
            height: 34px !important;
            min-height: 34px !important;
            font-size: 0.82rem !important;
            background-color: #000000 !important;
            color: #ffffff !important;
            border: 1px solid #444444 !important;
            border-radius: 8px !important;
            box-sizing: border-box !important;
            padding: 0 4px !important;
            letter-spacing: -0.3px !important;
        }
        section[data-testid="stSidebar"] div.stButton > button:hover {
            background-color: #222222 !important;
            border-color: #666666 !important;
        }
        section[data-testid="stSidebar"] div[data-testid="stTextInput"],
        section[data-testid="stSidebar"] div[data-testid="stSelectbox"],
        section[data-testid="stSidebar"] div[data-testid="stMultiSelect"] {
            margin-bottom: 12px !important;
            margin-top: 2px !important;
        }
        section[data-testid="stSidebar"] div[data-testid="stCheckbox"] {
            margin-top: 8px !important;
            margin-bottom: 12px !important;
        }
        section[data-testid="stSidebar"] label {
            margin-bottom: 3px !important;
            padding: 0 !important;
        }
        section[data-testid="stSidebar"] label p {
            font-size: 0.82rem !important;
            font-weight: 600 !important;
            letter-spacing: -0.3px !important;
            margin: 0 !important;
        }
        section[data-testid="stSidebar"] input,
        section[data-testid="stSidebar"] div[data-baseweb="select"] *,
        div[data-baseweb="popover"] * {
            font-size: 0.8rem !important;
            letter-spacing: -0.4px !important;
            line-height: 1.0 !important;
        }
        section[data-testid="stSidebar"] div[data-baseweb="select"] > div {
            min-height: 30px !important;
            padding: 1px 4px !important;
            line-height: 1.0 !important;
        }
        section[data-testid="stSidebar"] div[data-baseweb="tag"] {
            margin: 1px 2px !important;
            padding: 0px 4px !important;
            height: 20px !important;
            line-height: 1.0 !important;
            border-radius: 4px !important;
        }
        section[data-testid="stSidebar"] div[data-baseweb="tag"] span {
            font-size: 0.75rem !important;
            letter-spacing: -0.4px !important;
            line-height: 1.0 !important;
        }
        section[data-testid="stSidebar"] div[data-testid="stCheckbox"] span {
            font-size: 0.8rem !important;
            letter-spacing: -0.3px !important;
            line-height: 1.1 !important;
        }
        .custom-markdown-box {
            width: 100% !important;
        }
        .custom-markdown-box h1, .custom-markdown-box h2,
        .custom-markdown-box h3, .custom-markdown-box h4,
        .custom-markdown-box h5, .custom-markdown-box h6 {
            margin-left: 0px !important;
            margin-bottom: 0.5rem !important;
        }
        .custom-markdown-box p {
            margin-left: 1.2rem !important;
            word-break: keep-all !important;
            overflow-wrap: break-word !important;
            line-height: 1.65 !important;
        }
        .custom-markdown-box ol, .custom-markdown-box ul {
            margin-left: 1.2rem !important;
            padding-left: 1.2rem !important;
            margin-bottom: 0.8rem !important;
        }
        .custom-markdown-box li {
            margin-bottom: 0.4rem !important;
            line-height: 1.65 !important;
            word-break: keep-all !important;
            overflow-wrap: break-word !important;
        }
        .custom-markdown-box li > p {
            margin-left: 0px !important;
            display: inline !important;
        }
        section[data-testid="stSidebar"] div[data-testid="stHorizontalBlock"] {
            gap: 6px !important;
            align-items: center !important;
            width: 100% !important;
            margin-top: 6px !important;
        }
        section[data-testid="stSidebar"] div[data-testid="stMarkdownContainer"],
        section[data-testid="stSidebar"] div[data-testid="stMarkdownContainer"] > p {
            width: 100% !important;
            margin: 0 !important;
            padding: 0 !important;
        }
        .dday-box {
            background-color: #000000;
            color: #ffffff;
            font-weight: bold;
            font-size: 0.85rem;
            letter-spacing: -0.2px;
            height: 34px !important;
            line-height: 32px !important;
            text-align: center;
            border-radius: 8px;
            border: 1px solid #444444;
            width: 100% !important;
            display: block !important;
            box-sizing: border-box !important;
            margin: 0 !important;
            padding: 0 !important;
        }
        .header-aligned-buttons {
            margin-top: 0px !important;
            margin-bottom: 0.6rem !important;
            padding-top: 0px !important;
        }
    </style>
""", unsafe_allow_html=True)

# -----------------------------------------------------------------------------
# 6. 데이터 로드 헬퍼
# -----------------------------------------------------------------------------
@st.cache_data
def load_excel_data(uploaded_file):
    if uploaded_file is not None:
        excel_file = pd.read_excel(uploaded_file, sheet_name=None)
        df = pd.concat(excel_file.values(), ignore_index=True)
    else:
        default_file = "금형기술사_기출문제 통합.xlsx"
        if os.path.exists(default_file):
            excel_file = pd.read_excel(default_file, sheet_name=None)
            df = pd.concat(excel_file.values(), ignore_index=True)
        else:
            df = pd.DataFrame({
                '회차': [139, 139, 138, 138, 137],
                '교시': [1, 2, 1, 3, 4],
                '분류': ['프레스금형', '사출금형', '공통', '프레스금형', '사출금형'],
                '문제': [
                    '프로그레시브 금형에서 파일럿 핀의 역할과 종류를 설명하시오.',
                    '사출금형에서 2단 밀판(Ejector Plate) 구조와 작동 원리를 설명하시오.',
                    '금형 재료로 사용되는 고속도공구강(M42)의 특성을 설명하시오.',
                    '드로잉 가공 시 발생하는 결함의 종류와 대책을 설명하시오.',
                    '플라스틱 수지(PC, PA)의 유동 특성과 금형 설계 시 주의사항을 설명하시오.'
                ]
            })
    return df


# 통합교재: 별도 목록(구글 시트)과 PDF(Google Drive)를 사용하며
# 기존 기출문제 및 학습노트 시트는 수정하지 않는다.
TEXTBOOK_SHEET = "통합교재"
TEXTBOOK_HEADER = ["id", "title", "category", "topic", "description", "file_id", "filename", "updated_at"]


def textbook_sheet(create=False):
    gc = get_gspread_client()
    if not gc:
        raise RuntimeError("Google Sheets 인증을 확인하세요.")
    workbook = gc.open(st.secrets["sheets"]["notes_sheet"])
    try:
        return workbook.worksheet(TEXTBOOK_SHEET)
    except gspread.WorksheetNotFound:
        if not create:
            return None
        try:
            sheet = workbook.add_worksheet(title=TEXTBOOK_SHEET, rows=100, cols=len(TEXTBOOK_HEADER))
        except gspread.APIError:
            sheet = workbook.worksheet(TEXTBOOK_SHEET)
        if not sheet.row_values(1):
            sheet.update(range_name="A1:H1", values=[TEXTBOOK_HEADER], raw=True)
        return sheet


def textbook_records(sheet):
    if sheet is None:
        return []
    rows = sheet.get_all_values()
    if not rows:
        return []
    if rows[0][:len(TEXTBOOK_HEADER)] != TEXTBOOK_HEADER:
        raise RuntimeError("통합교재 목록의 헤더가 일치하지 않습니다.")
    return [dict(zip(TEXTBOOK_HEADER, (row + [""] * len(TEXTBOOK_HEADER))[:len(TEXTBOOK_HEADER)]))
            for row in rows[1:] if len(row) > 0 and row[0]]


def textbook_upload(uploaded):
    payload = uploaded.getvalue()
    if not payload.startswith(b"%PDF-") or len(payload) > 30 * 1024 * 1024:
        raise ValueError("30MB 이하의 정상 PDF 파일을 선택하세요.")
    filename = os.path.basename(uploaded.name)
    # My Drive에 비공개 파일로 저장: 기존 이미지 폴더의 공유 설정을 상속하지 않음.
    meta = {"name": filename, "mimeType": "application/pdf",
            "description": "금형기술사 학습 시스템 통합교재"}
    with get_drive_session() as session:
        resp = session.post("https://www.googleapis.com/upload/drive/v3/files",
            params={"uploadType": "multipart", "fields": "id,name,size"},
            files={"metadata": (None, json.dumps(meta, ensure_ascii=False), "application/json"),
                   "file": (filename, payload, "application/pdf")}, timeout=90)
        resp.raise_for_status()
        file_id = resp.json()["id"]
        if resp.json().get("size") and int(resp.json()["size"]) != len(payload):
            raise RuntimeError("업로드 용량이 일치하지 않습니다.")
    return file_id, filename


def textbook_row(sheet, book):
    cell = sheet.find(book["id"], in_column=1)
    if cell is None:
        raise RuntimeError("목록이 변경되었습니다. 다시 열어 확인하세요.")
    latest = (sheet.row_values(cell.row) + [""] * len(TEXTBOOK_HEADER))[:len(TEXTBOOK_HEADER)]
    if latest != [book.get(k, "") for k in TEXTBOOK_HEADER]:
        raise RuntimeError("다른 곳에서 교재가 수정되었습니다. 다시 열어 확인하세요.")
    return cell.row


def render_textbooks():
    st.title("📚 통합교재")
    password = str(st.secrets.get("chat_study_password", ""))
    # 기존 개인 학습 기록 비밀번호를 재사용하여 PDF가 공개 URL에 노출되지 않도록 한다.
    if not password:
        st.info("통합교재를 사용하려면 Streamlit Secrets에 chat_study_password를 설정하세요.")
        return
    if not st.session_state.get("chat_study_unlocked"):
        with st.form("textbook_unlock"):
            entered = st.text_input("학습 기록 비밀번호", type="password")
            submitted = st.form_submit_button("열기")
        if submitted:
            if hmac.compare_digest(entered.encode("utf-8"), password.encode("utf-8")):
                st.session_state.chat_study_unlocked = True
                st.rerun()
            st.error("비밀번호가 맞지 않습니다.")
        return
    if st.button("통합교재 잠그기", key="textbook_lock"):
        st.session_state.pop("chat_study_unlocked", None)
        st.session_state.pop("textbook_payload", None)
        st.rerun()
    try:
        sheet = textbook_sheet()
        books = textbook_records(sheet)
    except Exception:
        st.error("통합교재 목록을 불러오지 못했습니다. Google Sheets 연결을 확인하세요.")
        return
    filters = st.columns([1, 2])
    with filters[0]:
        category = st.selectbox("과목", ["전체"] + list(NOTE_CATEGORIES), key="textbook_category")
    with filters[1]:
        keyword = st.text_input("제목·주제 검색", key="textbook_search")
    matches = [b for b in books if (category == "전체" or b["category"] == category)
               and keyword.casefold() in " ".join([b["title"], b["topic"], b["description"]]).casefold()]
    st.caption(f"전체 {len(books)}권 · 검색 결과 {len(matches)}권")
    with st.expander("＋ 새 통합교재 등록"):
        with st.form("textbook_add"):
            title = st.text_input("교재 제목")
            subject = st.selectbox("과목", NOTE_CATEGORIES)
            topic = st.text_input("세부 주제", placeholder="예: 드로잉")
            description = st.text_area("학습 범위 및 설명")
            uploaded = st.file_uploader("교재 PDF", type=["pdf"])
            add = st.form_submit_button("등록 및 저장", type="primary")
        if add:
            if not title.strip() or not topic.strip() or uploaded is None:
                st.warning("교재 제목, 세부 주제, PDF를 입력하세요.")
            else:
                try:
                    sheet = textbook_sheet(create=True)
                    fid, filename = textbook_upload(uploaded)
                    row = [uuid.uuid4().hex, title.strip(), subject, topic.strip(), description.strip(),
                           fid, filename, get_kst_today().isoformat()]
                    sheet.append_row(row, value_input_option="RAW", table_range="A:H")
                    st.toast("통합교재가 저장되었습니다.")
                    st.rerun()
                except Exception:
                    st.error("교재를 저장하지 못했습니다. Drive 및 Sheets 연결을 확인하세요.")
    if not matches:
        st.info("등록된 통합교재가 없습니다." if not books else "검색 결과가 없습니다.")
        return
    matches.sort(key=lambda b: (b["category"], b["topic"], b["title"]))
    st.dataframe(pd.DataFrame([{"과목": b["category"], "주제": b["topic"], "교재 제목": b["title"],
                                "수정일": b["updated_at"]} for b in matches]),
                 hide_index=True, use_container_width=True)
    by_id = {b["id"]: b for b in matches}
    selected = st.selectbox("열람할 교재", list(by_id), format_func=lambda i: f'{by_id[i]["topic"]} · {by_id[i]["title"]}')
    book = by_id[selected]
    st.subheader(book["title"])
    if book["description"]:
        st.write(book["description"])
    st.caption(book["filename"])
    if re.fullmatch(r"[A-Za-z0-9_-]+", book["file_id"]):
        st.link_button("PDF 열기 · 인쇄", f'https://drive.google.com/file/d/{book["file_id"]}/view')
    if st.button("PDF 다운로드 준비", key=f"textbook_download_{selected}"):
        try:
            with get_drive_session() as session:
                resp = session.get(f'https://www.googleapis.com/drive/v3/files/{book["file_id"]}',
                                   params={"alt": "media"}, timeout=90)
                resp.raise_for_status()
                if not resp.content.startswith(b"%PDF-"):
                    raise RuntimeError("PDF 파일이 아닙니다.")
                st.session_state.textbook_payload = (book["file_id"], resp.content)
        except Exception:
            st.error("PDF를 불러오지 못했습니다. Drive 파일 접근 권한을 확인하세요.")
    prepared = st.session_state.get("textbook_payload")
    if prepared and prepared[0] == book["file_id"]:
        st.download_button("PDF 다운로드", data=prepared[1], file_name=book["filename"], mime="application/pdf")
    with st.expander("교재 수정 · 교체"):
        with st.form(f"textbook_edit_{selected}"):
            title = st.text_input("교재 제목", book["title"])
            options = list(dict.fromkeys([*NOTE_CATEGORIES, book["category"]]))
            subject = st.selectbox("과목", options, index=options.index(book["category"]))
            topic = st.text_input("세부 주제", book["topic"])
            description = st.text_area("학습 범위 및 설명", book["description"])
            replacement = st.file_uploader("새 PDF (선택 사항)", type=["pdf"])
            edit = st.form_submit_button("변경사항 저장", type="primary")
        if edit:
            if not title.strip() or not topic.strip():
                st.warning("교재 제목과 주제를 입력하세요.")
            else:
                try:
                    row_index = textbook_row(sheet, book)
                    fid, filename = (textbook_upload(replacement) if replacement else (book["file_id"], book["filename"]))
                    sheet.update(range_name=f"A{row_index}:H{row_index}", values=[[selected, title.strip(), subject,
                        topic.strip(), description.strip(), fid, filename, get_kst_today().isoformat()]], raw=True)
                    st.session_state.pop("textbook_payload", None)
                    st.toast("교재를 수정했습니다.")
                    st.rerun()
                except Exception:
                    st.error("교재 수정에 실패했습니다. 최신 목록을 다시 확인하세요.")
    with st.expander("목록에서 제거"):
        st.caption("Drive 원본 PDF는 보존되고 교재 목록에서만 제거됩니다.")
        confirm = st.checkbox("선택한 교재를 목록에서 제거합니다.", key=f"textbook_confirm_{selected}")
        if st.button("목록에서 제거", disabled=not confirm, key=f"textbook_delete_{selected}"):
            try:
                row_index = textbook_row(sheet, book)
                sheet.delete_rows(row_index)
                st.session_state.pop("textbook_payload", None)
                st.toast("교재를 목록에서 제거했습니다.")
                st.rerun()
            except Exception:
                st.error("목록에서 제거하지 못했습니다. 최신 목록을 다시 확인하세요.")


# -----------------------------------------------------------------------------
# 7. 사이드바 구성
# -----------------------------------------------------------------------------
with st.sidebar:
    uploaded_file = st.file_uploader("📂 엑셀 파일 업로드", type=['xlsx', 'xls'])
    
    if st.button("예상문제 · 채팅 기록", use_container_width=True,
                 type="primary" if st.session_state.main_mode == "chat_study" else "secondary"):
        st.session_state.main_mode = "chat_study"
        st.rerun()
    if st.button("데일리 암기카드", use_container_width=True,
                 type="primary" if st.session_state.main_mode == "daily_cards" else "secondary"):
        st.session_state.main_mode = "daily_cards"
        st.rerun()

    col_nav1, col_nav2 = st.columns(2)
    with col_nav1:
        btn_exam_type = "primary" if st.session_state.main_mode == "exam" else "secondary"
        if st.button("📝 기출문제", use_container_width=True, type=btn_exam_type, key="btn_nav_exam"):
            st.session_state.main_mode = "exam"
            st.session_state.show_detail = False
            st.rerun()

    with col_nav2:
        btn_note_type = "primary" if st.session_state.main_mode == "note" else "secondary"
        if st.button("📖 학습노트", use_container_width=True, type=btn_note_type, key="btn_nav_note"):
            st.session_state.main_mode = "note"
            st.rerun()

    if st.button("📚 통합교재", use_container_width=True,
                 type="primary" if st.session_state.main_mode == "textbooks" else "secondary",
                 key="btn_nav_textbooks"):
        st.session_state.main_mode = "textbooks"
        st.rerun()

    st.markdown("---")
    st.markdown("**🔍 문제 필터링**")

    search_keyword = st.text_input("문제 키워드 검색", placeholder="검색어 입력...", label_visibility="collapsed")

    df = load_excel_data(uploaded_file)

    for q in df['문제']:
        if q not in st.session_state.user_data:
            st.session_state.user_data[q] = {
                'clicks': 0, 'importance': 3, 
                'concept': '', 'answer': '', 'memo': '', 'search_query': '',
                'image_notes': []
            }
        else:
            st.session_state.user_data[q].setdefault('clicks', 0)
            st.session_state.user_data[q].setdefault('importance', 3)
            st.session_state.user_data[q].setdefault('concept', '')
            st.session_state.user_data[q].setdefault('answer', '')
            st.session_state.user_data[q].setdefault('memo', '')
            st.session_state.user_data[q].setdefault('search_query', '')
            st.session_state.user_data[q].setdefault('image_notes', [])

    df['조회수'] = df['문제'].apply(lambda x: st.session_state.user_data[x]['clicks'])
    df['중요도(별)'] = df['문제'].apply(lambda x: "⭐" * st.session_state.user_data[x]['importance'])

    def extract_number_key(x):
        digits = re.sub(r'[^0-9]', '', str(x))
        if digits:
            return (0, int(digits))
        return (1, str(x))

    rounds = sorted(list(df['회차'].unique()), key=extract_number_key, reverse=True)
    unique_periods = sorted(list(df['교시'].unique()))
    periods = [str(p) for p in unique_periods]
    categories = sorted(list(df['분류'].unique()))

    sel_rounds = st.multiselect("회차 선택 (복수)", options=rounds, default=[])
    sel_periods = st.multiselect("교시 선택 (복수)", options=periods, default=[])
    sel_categories = st.multiselect("분류 선택 (복수)", options=categories, default=[])

    sort_by_clicks = st.checkbox("자주 본 문제 순 정렬 (조회수 ⇧)")

    st.markdown("<div style='margin-top: 15px; border-top: 1px solid #333333; padding-top: 10px;'></div>", unsafe_allow_html=True)
    st.markdown(render_mini_calendar(), unsafe_allow_html=True)

    today_date = get_kst_today()
    if st.session_state.d_day_target:
        target_dt = datetime.strptime(st.session_state.d_day_target, "%Y-%m-%d").date()
        diff_days = (target_dt - today_date).days
        if diff_days > 0:
            d_day_str = f"D-{diff_days}"
        elif diff_days == 0:
            d_day_str = "D-Day"
        else:
            d_day_str = f"D+{abs(diff_days)}"
    else:
        d_day_str = "D-XX"

    col_d_btn, col_d_disp = st.columns([50, 50], gap="small", vertical_alignment="center")

    with col_d_btn:
        if st.button("D-Day 설정", use_container_width=True, key="btn_set_dday"):
            st.session_state.show_d_day_picker = not st.session_state.show_d_day_picker

    with col_d_disp:
        st.markdown(f"<div class='dday-box'>{d_day_str}</div>", unsafe_allow_html=True)

    if st.session_state.show_d_day_picker:
        default_val = datetime.strptime(st.session_state.d_day_target, "%Y-%m-%d").date() if st.session_state.d_day_target else get_kst_today()
        selected_date = st.date_input("목표 시험일 선택", value=default_val, key="d_day_picker_input")
        if st.button("확인 및 저장", use_container_width=True, key="btn_save_dday"):
            saved_date_str = selected_date.strftime("%Y-%m-%d")
            st.session_state.d_day_target = saved_date_str
            st.session_state.user_data["_d_day_target"] = saved_date_str
            save_user_data(st.session_state.user_data)
            st.session_state.show_d_day_picker = False
            st.rerun()

# -----------------------------------------------------------------------------
# 8. 필터링 조건 적용
# -----------------------------------------------------------------------------
filtered_df = df.copy()

if search_keyword.strip():
    filtered_df = filtered_df[
        filtered_df['문제'].astype(str).str.contains(search_keyword.strip(), case=False, na=False)
    ]

if sel_rounds:
    filtered_df = filtered_df[filtered_df['회차'].isin(sel_rounds)]

if sel_periods:
    filtered_df = filtered_df[filtered_df['교시'].astype(str).isin(sel_periods)]

if sel_categories:
    filtered_df = filtered_df[filtered_df['분류'].isin(sel_categories)]

if sort_by_clicks:
    filtered_df = filtered_df.sort_values(by='조회수', ascending=False)

# -----------------------------------------------------------------------------
# 9. 우측 화면 (기출문제 리스트 / 상세 / 학습노트 관리)
# -----------------------------------------------------------------------------
if st.session_state.main_mode == "daily_cards":
    render_daily_cards()
elif st.session_state.main_mode == "chat_study":
    render_chat_study()
elif st.session_state.main_mode == "textbooks":
    render_textbooks()
elif st.session_state.main_mode == "exam":
    if not st.session_state.show_detail:
        st.markdown("<h1>📚 금형기술사 기출문제 리스트</h1>", unsafe_allow_html=True)
        st.write("필터링된 문제 목록입니다. 목록에서 문제를 선택한 후 하단 버튼을 클릭하면 상세 학습 화면으로 이동합니다.")
        
        # 각 상세 탭의 실제 자료 유무를 학습노트 첨부 표기와 동일한 방식으로 표시한다.
        def exam_tab_status(question):
            data = st.session_state.user_data[question]

            def has_text(value):
                return isinstance(value, str) and bool(value.strip())

            return (
                "📄" if has_text(data.get("concept")) else "-",
                "📄" if has_text(data.get("answer")) else "-",
                "📎" if has_text(data.get("memo")) else "-",
                "🔍" if has_text(data.get("search_query")) else "-",
                "🖼️" if data.get("image_notes") else "-",
            )

        tab_columns = ["탭1", "탭2", "탭3", "탭4", "탭5"]
        exam_list_df = filtered_df.copy()
        tab_statuses = exam_list_df["문제"].map(exam_tab_status)
        for idx, column in enumerate(tab_columns):
            exam_list_df[column] = tab_statuses.map(lambda status, idx=idx: status[idx])

        event = st.dataframe(
            exam_list_df[['회차', '교시', '분류', '문제', *tab_columns, '조회수', '중요도(별)']], 
            use_container_width=True, 
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            column_config={
                "회차": st.column_config.Column("회차", width=60),
                "교시": st.column_config.Column("교시", width=60),
                "분류": st.column_config.Column("분류", width=110),
                "문제": st.column_config.Column("문제", width=680),
                "탭1": st.column_config.Column("1", width=36, help="답안 개념 설명"),
                "탭2": st.column_config.Column("2", width=36, help="모범 답안"),
                "탭3": st.column_config.Column("3", width=36, help="추가 자료 및 메모"),
                "탭4": st.column_config.Column("4", width=36, help="구글 검색 (직접 저장한 검색어)"),
                "탭5": st.column_config.Column("5", width=36, help="이미지 및 설명 자료"),
                "조회수": st.column_config.Column("조회수", width=70),
                "중요도(별)": st.column_config.Column("중요도(별)", width=100)
            }
        )
        
        q_options = list(filtered_df['문제'])
        if q_options:
            selected_rows = event.selection.get("rows", [])
            if selected_rows:
                row_idx = selected_rows[0]
                if row_idx < len(filtered_df):
                    st.session_state["sb_question"] = filtered_df.iloc[row_idx]['문제']
    
            if "sb_question" not in st.session_state or st.session_state["sb_question"] not in q_options:
                st.session_state["sb_question"] = q_options[0]
    
            selected_q = st.selectbox("학습할 문제 선택", options=q_options, key="sb_question")
            
            if st.button("✏️ 선택한 문제 학습하기", type="primary", use_container_width=False):
                st.session_state.user_data[selected_q]['clicks'] += 1
                save_user_data(st.session_state.user_data)
                
                st.session_state.current_q = selected_q
                st.session_state.show_detail = True
                st.rerun()
        else:
            st.warning("조건에 해당하는 문제가 없습니다. 좌측 사이드바 필터를 변경해 보세요.")
    
    else:
        q_text = st.session_state.current_q
        q_data = st.session_state.user_data[q_text]
        
        st.markdown("<div class='header-aligned-buttons'></div>", unsafe_allow_html=True)
        
        if st.button("⬅️ 리스트로 돌아가기", use_container_width=False):
            st.session_state.show_detail = False
            st.session_state.current_q = None
            st.rerun()
    
        col_prob, col_star = st.columns([82, 18], vertical_alignment="center")
    
        with col_prob:
            st.markdown(f"""
                <div style="background-color:#2d3748; padding: 8px 12px; border-radius: 8px; margin: 0px;">
                    <div style="color:#63b3ed; font-size: 1.05rem; font-weight: bold; line-height: 1.35; margin-bottom: 4px;">📝 {q_text}</div>
                    <span style="color:#e2e8f0; font-size: 0.85rem;">현재 조회수: {q_data['clicks']}회</span>
                </div>
            """, unsafe_allow_html=True)
    
        with col_star:
            new_importance = st.selectbox(
                "중요도 설정", 
                options=[1, 2, 3, 4, 5], 
                index=q_data['importance'] - 1,
                format_func=lambda x: "⭐" * x
            )
            if new_importance != q_data['importance']:
                st.session_state.user_data[q_text]['importance'] = new_importance
                save_user_data(st.session_state.user_data)
                st.rerun()
    
        tab1, tab2, tab3, tab4, tab5 = st.tabs([
            "📖 답안 개념 설명", 
            "✅ 모범 답안", 
            "📎 추가 자료 및 메모", 
            "🔍 구글 검색", 
            "🖼️ 이미지 및 설명 자료"
        ])
    
        # TAB 1: 답안 개념 설명
        with tab1:
            key_hide_concept = f"hide_concept_{q_text}"
            if key_hide_concept not in st.session_state:
                st.session_state[key_hide_concept] = True
            is_concept_hidden = st.session_state[key_hide_concept]
    
            col_t1, col_h1, col_b1 = st.columns([68, 16, 16], vertical_alignment="center")
            
            with col_t1:
                st.markdown("### 1. 답안 개념 설명")
                
            with col_h1:
                toggle_label = "👁️ 입력창 보이기" if is_concept_hidden else "🙈 입력창 숨기기"
                if st.button(toggle_label, key=f"btn_toggle_concept_{q_text}", use_container_width=True):
                    if f"concept_area_{q_text}" in st.session_state:
                        c_text = st.session_state[f"concept_area_{q_text}"]
                        st.session_state.user_data[q_text]['concept'] = c_text
                        save_user_data(st.session_state.user_data)
                    st.session_state[key_hide_concept] = not is_concept_hidden
                    st.rerun()
                    
            with col_b1:
                if st.button("💾 저장하기", key=f"save_concept_{q_text}", type="primary", use_container_width=True):
                    if f"concept_area_{q_text}" in st.session_state:
                        c_text = st.session_state[f"concept_area_{q_text}"]
                        st.session_state.user_data[q_text]['concept'] = c_text
                    save_user_data(st.session_state.user_data)
                    st.toast("개념 설명이 성공적으로 저장되었습니다!")
    
            if not is_concept_hidden:
                concept_text = st.text_area(
                    "개념을 정리하세요. (마크다운 지원)", 
                    value=q_data.get('concept', ''), 
                    height=180, 
                    key=f"concept_area_{q_text}",
                    label_visibility="collapsed"
                )
                if q_data.get('concept'):
                    st.write("---")
                    st.markdown("#### 📖 개념 설명 (서식 적용 화면)")
                    with st.container(border=True):
                        render_formatted_content(q_data['concept'])
            else:
                if q_data.get('concept'):
                    with st.container(border=True):
                        render_formatted_content(q_data['concept'])
                else:
                    st.caption("작성된 개념 설명이 없습니다. '입력창 보이기'를 눌러 내용을 입력해 보세요.")
    
        # TAB 2: 모범 답안
        with tab2:
            key_hide_answer = f"hide_answer_{q_text}"
            if key_hide_answer not in st.session_state:
                st.session_state[key_hide_answer] = True
            is_answer_hidden = st.session_state[key_hide_answer]
            
            col_t2, col_h2, col_b2 = st.columns([68, 16, 16], vertical_alignment="center")
            
            with col_t2:
                st.markdown("### 2. 실제 시험 모범 답안")
                
            with col_h2:
                toggle_label = "👁️ 입력창 보이기" if is_answer_hidden else "🙈 입력창 숨기기"
                if st.button(toggle_label, key=f"btn_toggle_answer_{q_text}", use_container_width=True):
                    if f"answer_area_{q_text}" in st.session_state:
                        answer_content = st.session_state[f"answer_area_{q_text}"]
                        st.session_state.user_data[q_text]['answer'] = answer_content
                        save_user_data(st.session_state.user_data)
                    st.session_state[key_hide_answer] = not is_answer_hidden
                    st.rerun()
                    
            with col_b2:
                if st.button("💾 저장하기", key=f"save_answer_{q_text}", type="primary", use_container_width=True):
                    if f"answer_area_{q_text}" in st.session_state:
                        answer_content = st.session_state[f"answer_area_{q_text}"]
                        st.session_state.user_data[q_text]['answer'] = answer_content
                    save_user_data(st.session_state.user_data)
                    st.toast("모범 답안이 성공적으로 저장되었습니다!")
    
            if not is_answer_hidden:
                answer_text = st.text_area(
                    "시험 양식에 맞춘 모범 답안을 작성하세요. (마크다운 지원)", 
                    value=q_data.get('answer', ''), 
                    height=180, 
                    key=f"answer_area_{q_text}",
                    label_visibility="collapsed"
                )
                if q_data.get('answer'):
                    st.write("---")
                    st.markdown("#### 📄 모범 답안 (서식 적용 화면)")
                    with st.container(border=True):
                        render_formatted_content(q_data['answer'])
            else:
                if q_data.get('answer'):
                    with st.container(border=True):
                        render_formatted_content(q_data['answer'])
                else:
                    st.caption("작성된 모범 답안이 없습니다. '입력창 보이기'를 눌러 내용을 입력해 보세요.")
    
        # TAB 3: 추가자료 및 메모
        with tab3:
            key_edit_memo = f"edit_memo_{q_text}"
            key_memo_area = f"memo_area_{q_text}"
            
            if key_edit_memo not in st.session_state:
                st.session_state[key_edit_memo] = False

            col_t3, col_b3 = st.columns([70, 30], vertical_alignment="center")
            
            with col_t3:
                st.markdown("### 3. 추가자료 및 메모")

            with col_b3:
                if st.session_state[key_edit_memo]:
                    if st.button("💾 저장하기", key=f"save_memo_{q_text}", type="primary", use_container_width=True):
                        if key_memo_area in st.session_state:
                            memo_content = st.session_state[key_memo_area]
                            st.session_state.user_data[q_text]['memo'] = memo_content
                            save_user_data(st.session_state.user_data)
                            st.toast("메모가 저장되었습니다!")
                        st.session_state[key_edit_memo] = False
                        st.rerun()
                else:
                    if st.button("✏️ 수정하기", key=f"btn_edit_memo_{q_text}", use_container_width=True):
                        st.session_state[key_edit_memo] = True
                        st.rerun()

            current_memo = st.session_state.user_data[q_text].get('memo', '')

            if st.session_state[key_edit_memo]:
                st.text_area(
                    "메모 내용 편집",
                    value=current_memo,
                    key=key_memo_area,
                    height=300,
                    label_visibility="collapsed"
                )
            else:
                if current_memo.strip():
                    with st.container(border=True):
                        render_formatted_content(current_memo)
                else:
                    st.info("등록된 추가자료나 메모가 없습니다. 우측 상단의 '✏️ 수정하기' 버튼을 눌러 작성해 보세요.")
    
        # TAB 4: 구글 검색
        with tab4:
            st.markdown("### 4. 구글 검색")
            search_key = f"exam_search_query_{q_text}"
            if search_key not in st.session_state:
                st.session_state[search_key] = q_data.get("search_query") or ""

            def save_exam_search_query():
                data = st.session_state.user_data[q_text]
                previous_query = data.get("search_query") or ""
                new_query = st.session_state[search_key].strip()
                if new_query == previous_query:
                    return
                data["search_query"] = new_query
                if not save_user_data(st.session_state.user_data):
                    data["search_query"] = previous_query
                    st.session_state[search_key] = previous_query

            search_query = st.text_input(
                "검색어 입력",
                key=search_key,
                placeholder="검색어를 직접 입력하세요",
                on_change=save_exam_search_query,
                help="Enter 키를 누르거나 입력창 밖을 클릭하면 저장됩니다. 검색어를 지우면 목록의 아이콘도 사라집니다."
            ).strip()

            if search_query:
                encoded_query = quote_plus(search_query)
                search_url = f"https://www.google.com/search?q={encoded_query}"
                
                st.markdown(
                    f"""
                    <a href="{search_url}" target="_blank">
                        <button style="background-color:#4285F4; color:white; border:none; padding:8px 16px; border-radius:5px; cursor:pointer; font-size:15px; font-weight:bold;">
                            🌐 구글에서 검색 결과 보기 (새 창)
                        </button>
                    </a>
                    """, 
                    unsafe_allow_html=True
                )
    
        # TAB 5: 이미지 및 설명 자료
        with tab5:
            st.markdown("### 5. 이미지 및 설명 자료")

            with st.expander("➕ 새 이미지 및 설명 추가하기", expanded=False):
                upload_revision_key = f"img_upload_revision_{q_text}"
                upload_revision = st.session_state.get(upload_revision_key, 0)
                upload_key = f"uploader_{q_text}_{upload_revision}"
                uploaded_imgs = st.file_uploader(
                    "이미지 파일 업로드 (복수 선택 가능)",
                    type=["png", "jpg", "jpeg", "webp", "gif"],
                    accept_multiple_files=True,
                    key=upload_key,
                    help="선택한 모든 이미지를 하나의 제목과 설명으로 묶어 저장합니다."
                )
                img_caption = st.text_input("제목/캡션", key=f"img_cap_{upload_key}")
                img_note = st.text_area("공통 이미지 설명 (마크다운 서식 지원)",
                                        height=150, key=f"img_note_{upload_key}")
                if uploaded_imgs:
                    st.caption(f"{len(uploaded_imgs)}개 이미지 선택됨 · 하나의 자료로 저장")

                if st.button("💾 이미지 및 설명 저장", key=f"btn_save_img_{q_text}", type="primary"):
                    if not uploaded_imgs:
                        st.warning("업로드할 이미지 파일을 선택해 주세요.")
                    else:
                        try:
                            new_images = upload_image_note_batch(uploaded_imgs)
                        except Exception as e:
                            st.error(f"이미지 업로드 실패: {e}. 기존 저장 자료는 변경되지 않았습니다.")
                        else:
                            stored_items = q_data['image_notes']
                            stored_items.append({
                                "id": uuid.uuid4().hex,
                                "caption": img_caption.strip() or uploaded_imgs[0].name,
                                "note": img_note,
                                "images": new_images,
                            })
                            if save_user_data(st.session_state.user_data):
                                st.session_state[upload_revision_key] = upload_revision + 1
                                st.toast(f"이미지 {len(new_images)}개를 한 자료로 저장했습니다!")
                                st.rerun()
                            else:
                                stored_items.pop()
                                st.error("이미지 정보를 저장하지 못했습니다. 다시 시도해 주세요.")

            st.write("---")
            image_notes_list = q_data.get('image_notes', [])
            st.markdown(f"#### 🖼️ 저장된 이미지 목록 ({len(image_notes_list)}개)")

            if not image_notes_list:
                st.caption("저장된 이미지 자료가 없습니다. 상단의 '➕ 새 이미지 및 설명 추가하기'를 눌러 자료를 등록해 보세요.")
            else:
                options_label = [
                    f"[{i+1}] {item.get('caption', '제목 없음')} · 이미지 {len(image_note_images(item))}장"
                    for i, item in enumerate(image_notes_list)
                ]
                selected_img_idx = st.selectbox(
                    "저장된 이미지 자료를 선택하세요",
                    options=range(len(image_notes_list)),
                    format_func=lambda i: options_label[i],
                    key=f"select_img_item_{q_text}"
                )
                selected_item = image_notes_list[selected_img_idx]
                selected_images = image_note_images(selected_item)
                # 자료가 삭제되어 인덱스가 이동해도 수정 위젯의 상태가 섞이지 않도록 한다.
                legacy_id = hashlib.sha256(str(selected_item.get("drive_file_id") or
                    selected_item.get("image_base64") or selected_item.get("caption", "")).encode()).hexdigest()[:16]
                item_key = f"{q_text}_{selected_img_idx}_{selected_item.get('id') or legacy_id}"
                key_edit_item = f"edit_item_{item_key}"
                col_img, col_text = st.columns([6, 4], gap="medium")

                with col_img:
                    st.markdown(f"##### 📷 {selected_item.get('caption', '이미지')}")
                    render_image_note_carousel(selected_images, height=500)

                with col_text:
                    col_n_title, col_n_btn = st.columns([60, 40], vertical_alignment="center")
                    with col_n_title:
                        st.markdown("##### 📝 이미지 설명")
                    with col_n_btn:
                        if st.session_state.get(key_edit_item, False):
                            if st.button("취소", key=f"cancel_{item_key}", use_container_width=True):
                                st.session_state[key_edit_item] = False
                                st.rerun()
                        else:
                            if st.button("✏️ 설명 수정", key=f"btn_edit_{item_key}", use_container_width=True):
                                st.session_state[key_edit_item] = True
                                st.rerun()

                    # 왼쪽 이미지 뷰어와 독립적으로 오른쪽 설명만 세로 스크롤한다.
                    with st.container(height=500, border=True):
                        if st.session_state.get(key_edit_item, False):
                            with st.form(key=f"edit_form_image_{item_key}"):
                                new_cap = st.text_input("제목/캡션 수정", value=selected_item.get('caption', ''))
                                new_note = st.text_area("설명 내용 수정", value=selected_item.get('note', ''), height=200)
                                extra_files = st.file_uploader("이 자료에 이미지 추가 (선택)",
                                    type=["png", "jpg", "jpeg", "webp", "gif"], accept_multiple_files=True)
                                if st.form_submit_button("💾 수정 저장", type="primary"):
                                    try:
                                        extras = upload_image_note_batch(extra_files) if extra_files else []
                                    except Exception as e:
                                        st.error(f"이미지 업로드 실패: {e}. 기존 자료는 변경되지 않았습니다.")
                                    else:
                                        updated = dict(selected_item)
                                        updated.update({"caption": new_cap.strip() or selected_item.get("caption", "이미지"),
                                                        "note": new_note})
                                        if extras:
                                            updated.pop("drive_file_id", None)
                                            updated.pop("image_base64", None)
                                            updated["images"] = selected_images + extras
                                            updated.setdefault("id", uuid.uuid4().hex)
                                        image_notes_list[selected_img_idx] = updated
                                        if save_user_data(st.session_state.user_data):
                                            st.session_state[key_edit_item] = False
                                            st.toast("이미지 자료가 수정되었습니다!")
                                            st.rerun()
                                        else:
                                            image_notes_list[selected_img_idx] = selected_item
                        else:
                            note_content = selected_item.get('note', '')
                            if note_content:
                                render_formatted_content(note_content)
                            else:
                                st.caption("작성된 설명 내용이 없습니다.")

                    if st.button("🗑️ 선택된 자료 삭제", key=f"del_img_{item_key}",
                                 help="선택된 제목의 이미지와 설명 전체를 삭제합니다."):
                        removed = image_notes_list.pop(selected_img_idx)
                        if save_user_data(st.session_state.user_data):
                            st.session_state.pop(key_edit_item, None)
                            st.toast("이미지 자료가 삭제되었습니다.")
                            st.rerun()
                        else:
                            image_notes_list.insert(selected_img_idx, removed)

elif st.session_state.main_mode == "note":

    if "selected_note_id" not in st.session_state:
        st.session_state.selected_note_id = None
    if "note_sub_mode" not in st.session_state:
        st.session_state.note_sub_mode = "list"

    # [1] 학습노트 상세 보기
    if st.session_state.note_sub_mode == "detail" and st.session_state.selected_note_id:
        note = next((n for n in st.session_state.notes if n["id"] == st.session_state.selected_note_id), None)
        
        if note:
            st.markdown("<div class='header-aligned-buttons'></div>", unsafe_allow_html=True)
            col_btn1, col_btn2, _ = st.columns([1.5, 1.5, 7])
            with col_btn1:
                if st.button("📋 노트목록", use_container_width=True):
                    st.session_state.note_sub_mode = "list"
                    st.session_state.selected_note_id = None
                    st.rerun()
            with col_btn2:
                if st.button("✏️ 편집", type="primary", use_container_width=True):
                    st.session_state.note_sub_mode = "edit"
                    st.rerun()

            st.markdown("<div style='margin-bottom: 10px;'></div>", unsafe_allow_html=True)

            with st.container(border=True):
                if note.get("content"):
                    render_formatted_content(note["content"])
                else:
                    st.info("작성된 노트 내용이 없습니다.")

            imgs = note.get("images", [])
            if not imgs and note.get("image_base64"):
                imgs = [note["image_base64"]]

            if imgs:
                st.markdown("<div style='margin-top: 15px; border-top: 1px solid #333; padding-top: 10px;'></div>", unsafe_allow_html=True)
                st.markdown("**🖼️ 첨부 이미지**")
                img_cols = st.columns(min(len(imgs), 3))
                for idx, b64_img in enumerate(imgs):
                    with img_cols[idx % len(img_cols)]:
                        show_stored_image(
                            b64_img, max_width=720,
                            download_key=f"note_image_original_{note['id']}_{idx}",
                            image_number=idx + 1,
                        )

            links = note.get("links", [])
            if not links and note.get("link"):
                links = [note["link"]]

            if links:
                st.markdown("<div style='margin-top: 15px; border-top: 1px solid #333; padding-top: 10px;'></div>", unsafe_allow_html=True)
                st.markdown("**🔗 관련 링크**")
                for link in links:
                    st.markdown(f"- [{link}]({link})")

        else:
            st.error("해당 노트를 찾을 수 없습니다.")
            if st.button("📋 노트목록으로 돌아가기"):
                st.session_state.note_sub_mode = "list"
                st.session_state.selected_note_id = None
                st.rerun()

    # [2] 학습노트 편집
    elif st.session_state.note_sub_mode == "edit" and st.session_state.selected_note_id:
        note = next((n for n in st.session_state.notes if n["id"] == st.session_state.selected_note_id), None)
        
        if note:
            st.markdown("<div class='header-aligned-buttons'></div>", unsafe_allow_html=True)
            col_b1, _ = st.columns([1.5, 8.5])
            with col_b1:
                if st.button("⬅️ 취소", use_container_width=True):
                    st.session_state.note_sub_mode = "detail"
                    st.rerun()

            st.markdown("<div style='margin-bottom: 8px;'></div>", unsafe_allow_html=True)
            st.subheader("✏️ 노트 편집")
            
            existing_links = note.get("links", [])
            if not existing_links and note.get("link"):
                existing_links = [note["link"]]
            existing_links_str = "\n".join(existing_links)

            existing_imgs = note.get("images", [])
            if not existing_imgs and note.get("image_base64"):
                existing_imgs = [note["image_base64"]]

            with st.form(key=f"edit_form_{note['id']}"):
                category = note.get("category")
                cat_idx = NOTE_CATEGORIES.index(category) if category in NOTE_CATEGORIES else 0
                edit_cat = st.selectbox("분류 (키워드)", NOTE_CATEGORIES, index=cat_idx)
                edit_title = st.text_input("노트 제목", value=note.get("title", ""))
                
                edit_content = st.text_area(
                    "노트 내용 (마크다운 및 수식 지원)", 
                    value=note.get("content", ""), 
                    height=240,
                    help="수식은 $$ F_{clamp} = P_{cavity} \\times A_{projected} $$ 형식으로 작성하면 더욱 깔끔하게 렌더링됩니다."
                )
                
                edit_links_raw = st.text_area(
                    "웹 링크 (URL - 줄바꿈으로 여러 개 입력)", 
                    value=existing_links_str, 
                    height=90, 
                    placeholder="https://example.com/1\nhttps://example.com/2"
                )
                
                uploaded_imgs = st.file_uploader("이미지 추가 첨부 (복수 선택 가능)", type=['png', 'jpg', 'jpeg', 'webp'], accept_multiple_files=True, help="원본 해상도와 파일 형식을 유지하여 저장합니다.")
                
                keep_imgs = []
                if existing_imgs:
                    st.caption("기존 첨부 이미지 (삭제하려는 항목에 체크하세요):")
                    img_cols = st.columns(3)
                    for img_idx, b64_img in enumerate(existing_imgs):
                        with img_cols[img_idx % 3]:
                            show_stored_image(b64_img)
                            is_delete = st.checkbox("삭제", key=f"chk_del_edit_{note['id']}_{img_idx}")
                            if not is_delete:
                                keep_imgs.append(b64_img)

                col_save, col_del = st.columns([1, 1])
                with col_save:
                    submit_edit = st.form_submit_button("💾 수정 저장", type="primary", use_container_width=True)
                with col_del:
                    delete_note = st.form_submit_button("🗑️ 노트 삭제", use_container_width=True)

                if submit_edit:
                    if uploaded_imgs:
                        for img_f in uploaded_imgs:
                            try:
                                keep_imgs.append(upload_image_to_drive(img_f))
                            except Exception as e:
                                st.error(f"이미지 업로드 실패: {e}")
                                st.stop()

                    updated_note = {
                        **note,
                        "category": edit_cat,
                        "title": edit_title,
                        "content": format_to_markdown(edit_content),
                        "links": [line.strip() for line in edit_links_raw.split('\n') if line.strip()],
                        "images": keep_imgs,
                        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    }
                    updated_notes = [
                        updated_note if current is note else current
                        for current in st.session_state.notes
                    ]
                    if not save_notes(updated_notes):
                        st.stop()
                    st.session_state.notes = updated_notes
                    st.toast("노트가 성공적으로 수정되었습니다!")
                    st.session_state.note_sub_mode = "detail"
                    st.rerun()

                if delete_note:
                    st.session_state.notes = [n for n in st.session_state.notes if n["id"] != note["id"]]
                    save_notes(st.session_state.notes)
                    st.toast("노트가 삭제되었습니다.")
                    st.session_state.note_sub_mode = "list"
                    st.session_state.selected_note_id = None
                    st.rerun()

    # [3] 학습노트 메인 리스트
    else:
        st.markdown("<h1>📖 학습노트 관리</h1>", unsafe_allow_html=True)
        st.write("나만의 금형기술사 서브노트 및 개념 정리 노트 목록입니다. 목록에서 노트를 선택하여 상세 내용을 확인하세요.")

        c_search, c_new, c_backup, c_save = st.columns([2.8, 1.2, 1.4, 1.1])
        with c_search:
            note_search_kw = st.text_input("🔍 노트 검색", placeholder="검색어 입력...", label_visibility="collapsed")
        with c_new:
            show_create_form = st.checkbox("➕ 새 노트 작성", value=False)
        with c_backup:
            show_backup_menu = st.checkbox("💾 데이터 백업/복원", value=False)
        with c_save:
            if st.button("💾 저장", type="primary", use_container_width=True):
                save_notes(st.session_state.notes)
                st.toast("학습노트가 저장되었습니다!", icon="✅")

        with st.expander("🛠️ 기존 Base64 이미지 Google Drive로 이전"):
            st.caption("먼저 JSON 백업을 다운로드하세요. 기존 이미지가 생략된 경우 원본 백업이 필요합니다.")
            if st.button("기존 이미지 Drive로 이전 시작", key="migrate_all_images"):
                import copy
                notes_copy = copy.deepcopy(st.session_state.notes)
                data_copy = copy.deepcopy(st.session_state.user_data)
                migrated_count = 0
                errors = []
                for note in notes_copy:
                    originals = note.get("images", []) or ([note["image_base64"]] if note.get("image_base64") else [])
                    result = []
                    for item in originals:
                        try:
                            new_item, changed = migrate_image_item(item)
                            result.append(new_item)
                            migrated_count += int(changed)
                        except Exception as e:
                            result.append(item)
                            errors.append(f"노트 {note.get('title')}: {e}")
                    if originals:
                        note["images"] = result
                        note.pop("image_base64", None)
                for question, entry in data_copy.items():
                    if not isinstance(entry, dict):
                        continue
                    for i, item in enumerate(entry.get("image_notes", [])):
                        if isinstance(item, dict) and isinstance(item.get("images"), list) and item["images"]:
                            for j, image in enumerate(item["images"]):
                                try:
                                    new_image, changed = migrate_image_item(image)
                                    item["images"][j] = new_image
                                    migrated_count += int(changed)
                                except Exception as e:
                                    errors.append(f"문제 {str(question)[:30]} 자료 {i+1} 이미지 {j+1}: {e}")
                        else:
                            try:
                                new_item, changed = migrate_image_item(item)
                                entry["image_notes"][i] = new_item
                                migrated_count += int(changed)
                            except Exception as e:
                                errors.append(f"문제 {str(question)[:30]} 이미지 {i+1}: {e}")
                ok_notes = save_notes(notes_copy)
                ok_data = save_user_data(data_copy)
                if ok_notes:
                    st.session_state.notes = notes_copy
                if ok_data:
                    st.session_state.user_data = data_copy
                st.info(f"Drive 이전 {migrated_count}건 시도 / 학습노트 저장: {ok_notes} / 기출문제 저장: {ok_data}")
                for err in errors[:15]:
                    st.warning(err)

        if show_backup_menu:
            with st.expander("💾 노트 데이터 백업 / 복원 (JSON 파일)", expanded=True):
                col_export, col_import = st.columns(2)
                with col_export:
                    notes_json_str = json.dumps(st.session_state.notes, ensure_ascii=False, indent=2)
                    st.download_button(
                        label="📥 노트 백업 다운로드",
                        data=notes_json_str,
                        file_name="notes_backup.json",
                        mime="application/json",
                        use_container_width=True
                    )
                with col_import:
                    uploaded_backup = st.file_uploader("📤 백업 파일 불러오기", type=["json"], key="restore_notes_uploader")
                    if uploaded_backup is not None:
                        if st.button("🔄 데이터 복원 적용", type="primary", use_container_width=True):
                            try:
                                loaded_backup_notes = json.load(uploaded_backup)
                                if isinstance(loaded_backup_notes, list):
                                    st.session_state.notes = loaded_backup_notes
                                    save_notes(st.session_state.notes)
                                    st.success("노트를 성공적으로 복원했습니다!")
                                    st.rerun()
                                else:
                                    st.error("올바른 백업 파일 형식이 아닙니다.")
                            except Exception as e:
                                st.error(f"복원 실패: {e}")

        if show_create_form:
            with st.expander("📝 새 학습노트 등록", expanded=True):
                with st.form(key="new_note_form"):
                    c1, c2 = st.columns([1, 2])
                    with c1:
                        new_cat = st.selectbox("분류", NOTE_CATEGORIES)
                    with c2:
                        new_title = st.text_input("노트 제목", placeholder="예: 2단 방출 시스템의 구조 및 특성")
                    
                    new_content = st.text_area(
                        "노트 내용 (마크다운 및 수식 지원)", 
                        height=180, 
                        placeholder="예시 수식 작성법:\n$$ F_{clamp} = P_{cavity} \\times A_{projected} $$"
                    )
                    
                    new_links_raw = st.text_area("웹 링크 (URL - 줄바꿈으로 여러 개 입력)", height=80, placeholder="https://example.com/1\nhttps://example.com/2")
                    uploaded_imgs = st.file_uploader("이미지 첨부 (복수 선택 가능)", type=['png', 'jpg', 'jpeg', 'webp'], accept_multiple_files=True, help="원본 해상도와 파일 형식을 유지하여 저장합니다.")
                    
                    submit_note = st.form_submit_button("💾 노트 등록", type="primary")
                    
                    if submit_note:
                        if not new_title.strip():
                            st.error("노트 제목을 입력해주세요.")
                        else:
                            formatted_content = new_content.strip()
                            links_list = [line.strip() for line in new_links_raw.split('\n') if line.strip()]
                            imgs_list = []
                            if uploaded_imgs:
                                for img_f in uploaded_imgs:
                                    try:
                                        imgs_list.append(upload_image_to_drive(img_f))
                                    except Exception as e:
                                        st.error(f"이미지 업로드 실패: {e}")
                                        st.stop()
                    
                            new_id = int(time.time())
                            new_entry = {
                                "id": new_id,
                                "category": new_cat,
                                "title": new_title.strip(),
                                "content": formatted_content,
                                "links": links_list,
                                "images": imgs_list,
                                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M")
                            }
                            updated_notes = [new_entry, *st.session_state.notes]
                            if not save_notes(updated_notes):
                                st.stop()
                            st.session_state.notes = updated_notes
                            st.toast("새 학습노트가 추가되었습니다!", icon="✅")
                    
                            st.session_state.selected_note_id = new_id
                            st.session_state.note_sub_mode = "detail"
                            st.rerun()

        filtered_notes = st.session_state.notes
        if note_search_kw.strip():
            kw = note_search_kw.strip().lower()
            filtered_notes = [
                n for n in filtered_notes
                if kw in n.get("title", "").lower() or kw in n.get("content", "").lower() or kw in n.get("category", "").lower()
            ]

        if not filtered_notes:
            st.info("등록된 학습노트가 없거나 검색 결과가 없습니다.")
        else:
            table_data = []
            for n in filtered_notes:
                has_img = "🖼️" if (n.get("images") or n.get("image_base64")) else ""
                has_link = "🔗" if (n.get("links") or n.get("link")) else ""
                attach_str = f"{has_img} {has_link}".strip()
                
                table_data.append({
                    "id": n["id"],
                    "분류": n.get("category", "기타기술"),
                    "노트 제목": n.get("title", "제목 없음"),
                    "첨부": attach_str if attach_str else "-",
                    "수정일": n.get("updated_at", "-")
                })
            
            notes_df = pd.DataFrame(table_data)

            event_note = st.dataframe(
                notes_df[['분류', '노트 제목', '첨부', '수정일']],
                use_container_width=True,
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row",
                column_config={
                    "분류": st.column_config.Column("분류", width=120),
                    "노트 제목": st.column_config.Column("노트 제목", width=620),
                    "첨부": st.column_config.Column("첨부", width=80),
                    "수정일": st.column_config.Column("수정일", width=120)
                }
            )

            title_options = list(notes_df['노트 제목'])
            selected_rows = event_note.selection.get("rows", [])
            
            if selected_rows:
                row_idx = selected_rows[0]
                if row_idx < len(notes_df):
                    st.session_state["sb_note_title"] = notes_df.iloc[row_idx]['노트 제목']

            if "sb_note_title" not in st.session_state or st.session_state["sb_note_title"] not in title_options:
                st.session_state["sb_note_title"] = title_options[0]

            selected_note_title = st.selectbox("상세 보기할 노트 선택", options=title_options, key="sb_note_title")

            if st.button("📖 선택한 노트 보기", type="primary", use_container_width=False):
                matched_note = next((n for n in filtered_notes if n.get("title") == selected_note_title), None)
                if matched_note:
                    st.session_state.selected_note_id = matched_note["id"]
                    st.session_state.note_sub_mode = "detail"
                    st.rerun()
