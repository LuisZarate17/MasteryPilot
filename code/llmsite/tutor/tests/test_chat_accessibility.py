"""Chat page accessibility, keyboard use, mobile height and error display.

The project has no JavaScript test runner, so these read the template (and the
built stylesheet) as text and assert on it, the way test_session_titles.py
does. They stop the markup and script that screen-reader and keyboard users
rely on from being dropped in a later edit.
"""

import re
from pathlib import Path

from .base import MasteryPilotTestCase

TUTOR = Path(__file__).resolve().parents[1]
CHAT_HTML = TUTOR / "templates" / "chat.html"
REPLY_CSS = TUTOR.parent / "static" / "css" / "tutor-reply.css"
APP_CSS = TUTOR.parent / "static" / "css" / "app.css"


def function_body(source, signature):
    """Source of one JS function, from its signature to the next top-level function."""
    start = source.index(signature)
    match = re.search(r"\n  (?:async )?function \w+\(", source[start + len(signature):])
    end = start + len(signature) + match.start() if match else len(source)
    return source[start:end]


def submit_handler(source):
    """The chat form's submit handler: send, wait, fail."""
    return source[
        source.index('chatForm.addEventListener("submit"'):
        source.index("// --- Quiz parsing helpers ---")
    ]


def grading_handler(source):
    """The quiz card's grading function (what its Check button runs)."""
    return source[
        source.index("async function gradeQuiz()"):
        source.index("// Build a quizAttempt shaped like")
    ]


def delete_handler(source):
    """The click handler that deletes a chat."""
    return source[
        source.index('if (e.target.classList.contains("delete-btn")) {\n      const id'):
        source.index("// --- Rename session ---")
    ]


class ChatPageTestCase(MasteryPilotTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.source = CHAT_HTML.read_text(encoding="utf-8")
        cls.css = APP_CSS.read_text(encoding="utf-8")
        cls.reply_css = REPLY_CSS.read_text(encoding="utf-8")


class ScreenReaderMarkupTests(ChatPageTestCase):
    def test_the_chat_log_is_a_polite_labelled_log(self):
        tag = re.search(r'<div id="chatLog"[^>]*>', self.source).group(0)

        self.assertIn('role="log"', tag)
        self.assertIn('aria-live="polite"', tag)
        self.assertIn('aria-label="Conversation"', tag)

    def test_the_message_input_has_a_label(self):
        self.assertIn(
            '<label for="chatInput" class="sr-only">Message to your tutor</label>',
            self.source,
        )
        self.assertIn('<input id="chatInput"', self.source)

    def test_waiting_is_announced_in_a_status_region(self):
        tag = re.search(r'<p id="chatStatus"[^>]*>', self.source).group(0)

        self.assertIn('role="status"', tag)
        self.assertIn("sr-only", tag)

    def test_the_quiz_modal_is_a_dialog_named_by_its_heading(self):
        tag = re.search(r'<div id="quizFeedbackModal"[^>]*>', self.source).group(0)

        self.assertIn('role="dialog"', tag)
        self.assertIn('aria-modal="true"', tag)
        labelled_by = re.search(r'aria-labelledby="([^"]+)"', tag).group(1)
        self.assertRegex(self.source, rf'<h3 id="{re.escape(labelled_by)}"[^>]*>Quiz Results</h3>')

    def test_the_quiz_result_glyphs_are_hidden_from_screen_readers(self):
        body = function_body(self.source, "function showQuizFeedbackModal(")

        self.assertIn("<span aria-hidden='true' class='inline-block h-6 w-6 bg-brand-600", body)
        self.assertIn("<span aria-hidden='true' class='inline-block h-6 w-6 bg-red-500", body)

    def test_loading_history_marks_the_log_busy_and_clears_it_in_finally(self):
        body = function_body(self.source, "async function loadSessionMessages(")

        self.assertIn('chatLog.setAttribute("aria-busy", "true");', body)
        self.assertLess(
            body.index('"aria-busy", "true"'), body.index('chatLog.innerHTML = ""')
        )
        finally_block = body[body.index("} finally {"):]
        self.assertIn('chatLog.setAttribute("aria-busy", "false");', finally_block)


class SessionListKeyboardTests(ChatPageTestCase):
    def setUp(self):
        self.item = function_body(self.source, "function renderSessionListItem(")

    def test_rename_and_delete_buttons_are_labelled_buttons(self):
        self.assertIn('type="button" class="rename-btn', self.item)
        self.assertIn('aria-label="Rename this chat" title="Rename this chat">✏️</button>', self.item)
        self.assertIn('type="button" class="delete-btn', self.item)
        self.assertIn('aria-label="Delete this chat" title="Delete this chat">🗑️</button>', self.item)

    def test_the_session_title_is_a_real_button_that_keeps_the_title_span(self):
        self.assertIn('<button type="button" class="session-open flex-1 text-left', self.item)
        self.assertIn("focus-visible:ring-2 focus-visible:ring-brand-500", self.item)
        self.assertRegex(
            self.item,
            r'<button type="button" class="session-open[^>]*><span class="session-title">'
            r"\$\{escapeHtml\(session\.title\)\}</span></button>",
        )

    def test_the_session_li_opens_the_chat_once_for_clicks_on_the_button(self):
        # The button has no handler of its own: its clicks bubble to the li.
        self.assertEqual(self.item.count("loadSessionMessages(session.id)"), 1)
        self.assertEqual(self.item.count("addEventListener"), 1)

    def test_the_open_chat_is_marked_with_aria_current(self):
        marker = function_body(self.source, "function markActiveSession(")
        loader = function_body(self.source, "async function loadSessionMessages(")

        self.assertIn('setAttribute("aria-current", "true")', marker)
        self.assertIn('removeAttribute("aria-current")', marker)
        self.assertIn("markActiveSession(sessionId);", loader)


class QuizModalFocusTests(ChatPageTestCase):
    def test_escape_closes_the_modal_through_the_shared_close_function(self):
        self.assertIn('e.key === "Escape"', self.source)
        self.assertIn(
            'closeQuizFeedback.addEventListener("click", closeQuizFeedbackModal);', self.source
        )
        keydown = self.source[self.source.index('document.addEventListener("keydown"'):]
        self.assertIn("closeQuizFeedbackModal();", keydown.split('e.key !== "Tab"')[0])

    def test_tab_is_kept_inside_the_modal(self):
        keydown = self.source[self.source.index('document.addEventListener("keydown"'):]

        self.assertIn('e.key !== "Tab"', keydown)
        self.assertIn("e.shiftKey && document.activeElement === first", keydown)
        self.assertIn("last.focus();", keydown)

    def test_opening_focuses_close_and_closing_restores_focus(self):
        opening = function_body(self.source, "function showQuizFeedbackModal(")
        closing = function_body(self.source, "function closeQuizFeedbackModal(")

        self.assertIn("quizModalOpener = document.activeElement;", opening)
        self.assertIn("closeQuizFeedback.focus();", opening)
        self.assertIn("document.contains(opener)", closing)
        self.assertIn("(canFocusOpener ? opener : chatInput).focus();", closing)


class MobileHeightTests(ChatPageTestCase):
    def test_the_chat_section_uses_dvh_where_the_browser_knows_it(self):
        self.assertIn("h-[calc(100vh-7.5rem)]", self.source)
        self.assertIn("supports-[height:100dvh]:h-[calc(100dvh-7.5rem)]", self.source)

    def test_the_built_stylesheet_has_the_dvh_rule_inside_supports(self):
        self.assertRegex(
            self.css,
            r"@supports \(height:100dvh\)\{[^}]*height:calc\(100dvh - 7\.5rem\)",
        )

    def test_the_built_stylesheet_has_the_screen_reader_and_notice_classes(self):
        for name in ("sr-only", "bg-amber-50", "border-amber-300", "text-amber-900"):
            with self.subTest(name=name):
                self.assertRegex(self.css, rf"\.{re.escape(name)}\{{")


class FailureDisplayTests(ChatPageTestCase):
    def test_a_model_error_is_shown_as_a_banner_not_a_tutor_bubble(self):
        self.assertIn(
            'failSend(data.model_text || "The tutor could not answer. Please try again.")',
            self.source,
        )

    def test_no_failure_is_dressed_up_as_a_tutor_message(self):
        self.assertNotIn('appendMessage("model", "Error', self.source)
        self.assertNotIn('showQuizFeedbackModal("Error', self.source)

    def test_failed_replies_still_restore_the_students_message(self):
        submit = submit_handler(self.source)

        # Every failure path (HTTP error, model error, network error) goes
        # through failSend, which puts the message back in the box.
        self.assertIn("failSend(await describeFailure(res));", submit)
        self.assertIn("failSend(describeNetworkError(err));", submit)
        self.assertEqual(submit.count("failSend("), 3)  # the three call sites
        restore = submit[submit.index("const restoreMessage"):submit.index("const retrySend")]
        self.assertIn("if (userBubble) userBubble.remove();", restore)
        self.assertIn("if (chatInput.value) return false;", restore)
        self.assertIn("chatInput.value = text;", restore)
        failure = submit[submit.index("const failSend"):submit.index("try {")]
        self.assertIn("const restored = restoreMessage();", failure)

    def test_a_stale_failed_send_does_nothing_visible(self):
        failure = submit_handler(self.source)
        failure = failure[failure.index("const failSend"):failure.index("try {")]

        # The epoch guard comes first, so neither the bubble removal nor the
        # restore into the box happens for a chat that is no longer open.
        self.assertIn("if (epoch !== chatEpoch) return;", failure)
        self.assertLess(
            failure.index("if (epoch !== chatEpoch) return;"),
            failure.index("restoreMessage();"),
        )
        # And a status that is another actor's is left alone.
        self.assertIn("if (token !== chatStatusToken) return;", failure)
        self.assertLess(
            failure.index("restoreMessage();"),
            failure.index("if (token !== chatStatusToken) return;"),
        )

    def test_a_failed_send_offers_retry_and_the_box_line_only_if_the_text_is_back(self):
        failure = submit_handler(self.source)
        failure = failure[failure.index("const failSend"):failure.index("try {")]

        self.assertIn(
            'endSentence(message) + (restored ? " Your message is still in the box." : "")',
            failure,
        )
        self.assertIn("retry: restored ? retrySend : null", failure)

    def test_a_failure_banner_is_an_alert_set_as_text(self):
        body = function_body(self.source, "function showBanner(")

        self.assertIn('box.setAttribute("role", "alert")', body)
        self.assertIn("strong.textContent = title;", body)
        self.assertIn("document.createTextNode(detail)", body)
        self.assertIn('button.textContent = "Try again";', body)
        self.assertNotIn("innerHTML", body)

    def test_describe_failure_never_puts_raw_text_on_the_page_as_html(self):
        body = function_body(self.source, "async function describeFailure(")

        self.assertNotIn("innerHTML", body)
        self.assertIn('startsWith("<")', body)
        self.assertIn("body.length <= 300", body)
        self.assertIn("The tutor could not answer (error ${res.status}). Please try again.", body)

    def test_a_network_failure_gets_a_plain_message(self):
        body = function_body(self.source, "function describeNetworkError(")

        self.assertIn("Could not reach the server. Check your connection and try again.", body)

    def test_quiz_grading_failures_show_the_friendly_message_in_the_modal(self):
        grading = self.source[
            self.source.index("async function gradeQuiz()"):
            self.source.index("// Build a quizAttempt shaped like")
        ]

        self.assertIn("showQuizFeedbackModal(await describeFailure(res));", grading)
        self.assertIn("showQuizFeedbackModal(describeNetworkError(err));", grading)

    def test_loading_a_chat_reports_failures_in_the_banner_with_a_retry(self):
        body = function_body(self.source, "async function loadSessionMessages(")

        self.assertIn("failLoad(await describeFailure(res));", body)
        self.assertIn("failLoad(await describeFailure(initRes));", body)
        self.assertIn("failLoad(describeNetworkError(err));", body)
        self.assertEqual(body.count('setChatStatus("failed"'), 1)
        self.assertIn('setChatStatus("failed", { detail, retry });', body)

    def test_a_stale_load_shows_no_failure(self):
        body = function_body(self.source, "async function loadSessionMessages(")
        fail = body[body.index("const failLoad"):body.index("try {")]

        self.assertIn("if (epoch !== chatEpoch || token !== chatStatusToken) return;", fail)

    def test_a_failed_new_chat_uses_the_banner_not_an_alert(self):
        body = function_body(self.source, "async function startNewChat(")

        self.assertIn('title: "Could not start a new chat."', body)
        self.assertIn("startNewChat();", body)
        self.assertIn("fail(await describeFailure(res));", body)
        self.assertIn("fail(describeNetworkError(err));", body)
        self.assertIn("if (epoch !== chatEpoch || token !== chatStatusToken) return;", body)


class SlowReplyTests(ChatPageTestCase):
    def test_the_thinking_bubble_admits_a_slow_reply_after_eight_seconds(self):
        body = function_body(self.source, "function showThinking(")

        self.assertIn('label.textContent = "Thinking…";', body)
        self.assertIn("Still thinking. This one is taking a little longer.", body)
        self.assertIn("}, 8000);", body)

    def test_after_thirty_seconds_an_info_banner_says_the_reply_is_coming(self):
        body = function_body(self.source, "function showThinking(")

        self.assertIn("This is taking longer than usual.", body)
        self.assertIn(
            "Your reply will appear here when it is ready. You do not need to refresh.", body
        )
        self.assertIn('showBanner("info", title, detail, null);', body)
        self.assertIn("}, 30000);", body)

    def test_leaving_any_state_stops_both_timers_and_removes_the_bubble(self):
        body = function_body(self.source, "function setChatStatus(")

        self.assertIn("clearTimeout(slowReplyTimer);", body)
        self.assertIn("clearTimeout(longReplyTimer);", body)
        self.assertIn("thinkingRow.remove()", body)
        self.assertIn('chatBanner.textContent = "";', body)

    def test_a_slow_reply_is_never_aborted(self):
        self.assertNotIn("AbortController", self.source)


class ChatStatusTests(ChatPageTestCase):
    def test_thinking_is_announced_because_its_row_is_hidden(self):
        # The thinking row is aria-hidden, so #chatStatus is the only place a
        # screen reader hears that the tutor is working.
        body = function_body(self.source, "function showThinking(")

        self.assertIn('chatStatusLive.textContent = "The tutor is thinking.";', body)

    def test_the_banner_slot_sits_between_the_log_and_the_composer(self):
        log = self.source.index('<div id="chatLog"')
        slot = self.source.index('<div id="chatBanner">')
        form = self.source.index('<form id="chatForm"')

        self.assertLess(log, slot)
        self.assertLess(slot, form)

    def test_the_old_typing_indicator_and_notice_and_alert_are_gone(self):
        for name in (
            "typing-alert", "showTypingAlert", "removeTypingAlert", "appendNotice",
            "Your AI tutor is typing", "Initializing...", "alert(",
        ):
            with self.subTest(name=name):
                self.assertNotIn(name, self.source)

    def test_every_former_call_site_goes_through_the_status_helper(self):
        submit = submit_handler(self.source)
        grading = grading_handler(self.source)
        starter = function_body(self.source, "async function startNewChat(")
        loader = function_body(self.source, "async function loadSessionMessages(")

        self.assertIn('const token = setChatStatus("thinking");', submit)
        self.assertIn("endChatStatus(token);", submit)
        self.assertIn('setChatStatus("failed", {', submit)
        self.assertIn('const token = setChatStatus("thinking");', grading)
        self.assertIn("endChatStatus(token);", grading)
        self.assertIn('const token = setChatStatus("getting-ready");', starter)
        self.assertIn('setChatStatus("failed", {', starter)
        self.assertIn(
            'let token = setChatStatus(firstChatShown ? "idle" : "getting-ready");', loader
        )
        self.assertIn('token = setChatStatus("getting-ready");', loader)
        self.assertEqual(loader.count("endChatStatus(token);"), 2)
        self.assertEqual(self.source.count("function setChatStatus("), 1)

    def test_a_status_is_owned_by_a_token_and_only_its_owner_can_end_it(self):
        setter = function_body(self.source, "function setChatStatus(")
        ender = function_body(self.source, "function endChatStatus(")

        self.assertIn("const token = ++chatStatusToken;", setter)
        self.assertIn("return token;", setter)
        self.assertIn("if (token === chatStatusToken) setChatStatus(\"idle\");", ender)

    def test_the_helper_owns_the_composer_state_and_placeholder(self):
        setter = function_body(self.source, "function setChatStatus(")
        body = function_body(self.source, "function applyComposerState(")

        self.assertIn("applyComposerState();", setter)
        self.assertIn("chatInput.disabled = gettingReady || quizOpen;", body)
        self.assertIn("const quizOpen = quizBlocksChat();", body)
        self.assertIn('"Finish or skip the quiz to keep chatting"', body)
        self.assertIn('chatStatusKind === "thinking"', body)
        self.assertRegex(
            body,
            r'chatInput\.placeholder = gettingReady \? "Your tutor is getting ready"\s*'
            r': quizOpen \? "Finish or skip the quiz to keep chatting" : normalPlaceholder;',
        )
        self.assertIn('placeholder="Type your question..."', self.source)

    def test_the_thinking_bubble_is_tutor_shaped_but_marked_as_not_a_reply(self):
        row = function_body(self.source, "function tutorShapedRow(")

        self.assertIn('row.setAttribute("aria-hidden", "true");', row)
        self.assertIn('"h-8 w-8 rounded-full bg-brand-600 shrink-0"', row)
        self.assertIn("bg-gray-100 rounded-2xl", row)
        self.assertIn('tutorShapedRow("chat-thinking", "chat-wait-bubble")', self.source)
        self.assertIn('tutorShapedRow("chat-getting-ready", "chat-ready-bubble")', self.source)

    def test_getting_ready_wording_and_skeleton(self):
        body = function_body(self.source, "function showGettingReady(")

        self.assertIn("Getting your tutor ready…", body)
        self.assertIn(
            "The first chat of the day can take up to a minute. You do not need to refresh.", body
        )
        self.assertIn('line.className = "chat-skeleton"', body)
        self.assertIn("i < 2", body)

    def test_failure_wording_default(self):
        body = function_body(self.source, "function showFailureBanner(")

        self.assertIn("The tutor did not answer.", body)

    def test_status_text_is_built_with_text_content_never_html(self):
        for signature in (
            "function setChatStatus(", "function tutorShapedRow(", "function showThinking(",
            "function showGettingReady(", "function showFailureBanner(", "function showBanner(",
        ):
            with self.subTest(signature=signature):
                body = function_body(self.source, signature)
                self.assertNotIn("innerHTML", body)
                self.assertNotIn("insertAdjacentHTML", body)

    def test_retry_for_a_failed_send_focuses_the_box_then_resubmits_if_it_has_text(self):
        submit = submit_handler(self.source)
        retry = submit[submit.index("const retrySend"):submit.index("const failSend")]

        self.assertLess(
            retry.index("chatInput.focus();"),
            retry.index("if (chatInput.value.trim()) chatForm.requestSubmit();"),
        )

    def test_a_reply_that_arrives_late_only_ends_its_own_wait(self):
        submit = submit_handler(self.source)
        late = submit[submit.index("} else if (epoch === chatEpoch) {"):]

        # Same chat: the reply is shown, but the status is only ended by token, so
        # a new chat still being made keeps its getting-ready state.
        self.assertLess(
            late.index("endChatStatus(token);"), late.index('appendMessage("model"')
        )
        self.assertNotIn('setChatStatus("idle")', submit)
        # A different chat: nothing is appended.
        self.assertEqual(submit.count('appendMessage("model"'), 1)

    def test_a_message_that_lands_during_a_status_goes_above_its_row(self):
        body = function_body(self.source, "function appendMessage(")

        self.assertIn("const statusRow = thinkingRow || gettingReadyRow;", body)
        self.assertIn("chatLog.insertBefore(div,", body)

    def test_switching_chats_clears_the_status(self):
        loader = function_body(self.source, "async function loadSessionMessages(")

        self.assertIn("const epoch = ++chatEpoch;", loader)
        self.assertLess(
            loader.index('chatLog.innerHTML = "";'),
            loader.index('let token = setChatStatus(firstChatShown ? "idle" : "getting-ready");'),
        )

    def test_a_new_chat_changes_the_epoch_only_when_it_is_committed(self):
        body = function_body(self.source, "async function startNewChat(")
        # function_body runs to the next function; stop at the next section.
        body = body.split("// --- Load sessions on page load ---")[0]

        self.assertNotIn("++chatEpoch", body)
        self.assertIn("const epoch = chatEpoch;", body)
        self.assertEqual(body.count("chatEpoch++;"), 1)
        stale = body.index("if (epoch !== chatEpoch) return;")
        commit = body.index("chatEpoch++;")
        self.assertLess(body.index('prepend(li)'), stale)
        self.assertLess(stale, commit)
        self.assertLess(commit, body.index("currentSessionId = data.id;"))
        self.assertLess(commit, body.index('chatLog.innerHTML = "";'))
        self.assertIn('setChatStatus("idle");', body[commit:])

    def test_the_new_button_is_disabled_while_a_chat_is_being_made(self):
        body = function_body(self.source, "async function startNewChat(")

        self.assertIn("newSessionButton.disabled = true;", body)
        finally_block = body[body.index("} finally {"):]
        self.assertIn("creatingChat = false;", finally_block)
        self.assertIn("newSessionButton.disabled = false;", finally_block)
        self.assertRegex(self.reply_css, r"#newSession:disabled\s*\{[^}]*opacity:\s*0\.5")

    def test_retrying_a_load_or_a_new_chat_moves_focus_to_the_log(self):
        loader = function_body(self.source, "async function loadSessionMessages(")
        starter = function_body(self.source, "async function startNewChat(")
        tag = re.search(r'<div id="chatLog"[^>]*>', self.source).group(0)

        self.assertIn('tabindex="-1"', tag)
        retry = loader[loader.index("const retry"):loader.index("const failLoad")]
        self.assertLess(retry.index("chatLog.focus();"), retry.index("loadSessionMessages(sessionId);"))
        retry = starter[starter.index("retry: () => {"):]
        self.assertLess(retry.index("chatLog.focus();"), retry.index("startNewChat();"))

    def test_clicking_the_chat_that_is_already_open_does_nothing(self):
        item = function_body(self.source, "function renderSessionListItem(")

        self.assertLess(
            item.index("if (String(session.id) === String(currentSessionId)) return;"),
            item.index("loadSessionMessages(session.id)"),
        )

    def test_deleting_a_chat_resets_the_page_only_if_it_was_the_open_one(self):
        handler = delete_handler(self.source)

        self.assertIn("if (id === String(currentSessionId)) {", handler)
        guarded = handler[handler.index("if (id === String(currentSessionId)) {"):]
        self.assertIn('chatLog.innerHTML = "";', guarded)
        self.assertIn("chatEpoch++;", guarded)
        self.assertIn('setChatStatus("idle");', guarded)
        # The list item goes either way, before the guard.
        self.assertLess(
            handler.index('e.target.closest("li").remove();'),
            handler.index("if (id === String(currentSessionId)) {"),
        )
        self.assertNotIn('chatLog.innerHTML = "";', handler.split("if (id === String(currentSessionId)) {")[0])

    def test_a_graded_quiz_is_not_added_to_a_chat_that_has_changed(self):
        grading = grading_handler(self.source)

        self.assertLess(
            grading.index("const epoch = chatEpoch;"), grading.index("await fetch(")
        )
        self.assertIn("if (gradedQuizText && attempt && epoch === chatEpoch) {", grading)
        # The card and the quiz state are touched only while this is still the
        # open chat: after a switch the state belongs to the chat now open.
        tail = grading[grading.index("if (epoch === chatEpoch && quizUi === ui) {"):]
        self.assertIn("endChatStatus(token);", tail)
        self.assertIn("applyComposerState();", tail)
        self.assertNotIn('setChatStatus("idle")', grading)

    def test_the_dots_stop_and_the_skeleton_holds_still_for_reduced_motion(self):
        rule = re.search(
            r"@media \(prefers-reduced-motion: reduce\)\s*\{(.*?)\n\}", self.reply_css, re.S
        ).group(1)

        self.assertIn(".chat-dots i", rule)
        self.assertIn(".chat-skeleton", rule)
        self.assertIn("animation: none;", rule)

    def test_the_stylesheet_styles_the_banners_and_hides_an_empty_slot(self):
        self.assertIn("#chatBanner:empty", self.reply_css)
        self.assertIn(".chat-banner--danger", self.reply_css)
        self.assertIn(".chat-banner--info", self.reply_css)
        self.assertIn("@keyframes chat-bounce", self.reply_css)

    def test_a_disabled_send_button_looks_disabled(self):
        self.assertRegex(self.reply_css, r"#chat-send-button:disabled\s*\{[^}]*opacity:\s*0\.5")
