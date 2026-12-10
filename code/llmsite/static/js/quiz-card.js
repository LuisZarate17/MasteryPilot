// The quiz card's heading. The tutor names the topic of a quiz in a "title"
// field beside "test"; it is model text, so it is only ever shown as text. A
// quiz with no usable title is headed by its size instead.

var QUIZ_TITLE_MAX = 80;

// The title in a parsed quiz payload, as one short plain line, or "".
function quizTitleOf(parsed) {
  if (!parsed || typeof parsed !== "object" || typeof parsed.title !== "string") return "";
  return parsed.title.replace(/\s+/g, " ").trim().slice(0, QUIZ_TITLE_MAX).trim();
}

// What the card is headed: the title, or "Quick quiz · 3 questions".
function quizHeading(title, questionCount) {
  if (typeof title === "string" && title.trim()) return title.trim();
  var n = Number(questionCount) || 0;
  return "Quick quiz · " + n + (n === 1 ? " question" : " questions");
}

// --- Resume, counts and the blank-question line (pure, so Node can test them) ---

function quizOptionLetter(i) {
  return String.fromCharCode(65 + (i % 26));
}

function quizCountText(answered, total) {
  return answered + " of " + total + " answered";
}

// The line shown before checking a quiz with blank questions. Numbers are 1-based.
function quizBlankPrompt(numbers) {
  var n = numbers.length;
  if (n === 0) return "";
  if (n === 1) return "Question " + numbers[0] + " is blank. Check anyway?";
  if (n > 3) return n + " questions are blank. Check anyway?";
  return "Questions " + numbers.slice(0, -1).join(", ") + " and " + numbers[n - 1] +
    " are blank. Check anyway?";
}

// Which quiz message in a chat's history is still waiting to be answered, so a
// reload can put its card back. questionCounts has one entry per quiz-shaped
// message, oldest first; attempts is the server's quiz_attempts list in the same
// order. Returns an index into questionCounts, or -1 when the quiz is not
// provably the live one. "Active" is what the server will still grade: a quiz
// that a newer one replaced has no answer either but is marked "submitted", and
// answering it could only be graded against the wrong quiz.
function quizResumeTarget(questionCounts, attempts) {
  var last = questionCounts.length - 1;
  if (last < 0 || !Array.isArray(attempts) || attempts.length !== questionCounts.length) return -1;
  var a = attempts[last];
  if (!a || a.status !== "active" || a.has_submission) return -1;
  if (!Array.isArray(a.items) || a.items.length !== questionCounts[last]) return -1;
  return last;
}

// --- The card ---

var quizCardSeq = 0;

// The questions of a parsed quiz: its object-valued entries. The card, the
// resume check and the announcement all count this way.
function quizQuestionCount(quizObj) {
  return Object.keys(quizObj).filter(function (qid) {
    return quizObj[qid] && typeof quizObj[qid] === "object";
  }).length;
}

function quizEl(tag, className, text) {
  var el = document.createElement(tag);
  if (className) el.className = className;
  if (text) el.textContent = text;
  return el;
}

function quizAnswered(inputs) {
  return inputs.some(function (input) {
    return input.type === "radio" ? !!input.checked : String(input.value || "").trim() !== "";
  });
}

// Builds the inline quiz card: a form with a fieldset and legend per question,
// real radios under the lettered rows, a count, "Skip this quiz" and "Check my
// answers". deps: renderInline(text) -> sanitised HTML for question and option
// text, onSubmit(), onFoldChange(folded). Question and option text is model
// text: only ever set through renderInline, the qid only through setAttribute
// and the heading only as text. Returns the form plus what the page drives.
function buildQuizCard(quizObj, title, deps) {
  var uid = ++quizCardSeq;
  var entries = Object.keys(quizObj).filter(function (qid) {
    return quizObj[qid] && typeof quizObj[qid] === "object";
  });
  var heading = quizHeading(title, entries.length);
  var n = entries.length;

  var form = quizEl("form", "quiz-card");
  form.setAttribute("aria-labelledby", "quizHeading" + uid);
  // The log announces additions; a whole quiz read out at once is noise. The
  // page announces one short line instead.
  form.setAttribute("aria-live", "off");
  form.setAttribute("novalidate", "");

  var head = quizEl("div", "quiz-card__head");
  var h2 = quizEl("h2", "", heading);
  h2.id = "quizHeading" + uid;
  head.appendChild(h2);
  head.appendChild(quizEl("p", "", n + (n === 1 ? " question" : " questions") +
    ". Take your time. Nothing is timed."));
  form.appendChild(head);

  var body = quizEl("div", "quiz-card__body");
  var groups = [];
  entries.forEach(function (qid, idx) {
    var qdata = quizObj[qid];
    var inputs = [];
    var fieldset = quizEl("fieldset", "quiz-q");
    var legend = quizEl("legend");
    legend.appendChild(quizEl("span", "quiz-q__n", "Question " + (idx + 1)));
    var text = quizEl("span", "quiz-q__text");
    text.innerHTML = deps.renderInline(String(qdata.question || ""));
    legend.appendChild(text);
    fieldset.appendChild(legend);

    if (qdata.type === "multiple-choice" && Array.isArray(qdata.answers)) {
      var opts = quizEl("div", "quiz-opts");
      qdata.answers.forEach(function (ans, i) {
        var label = quizEl("label", "quiz-opt");
        var input = quizEl("input");
        input.type = "radio";
        input.setAttribute("name", qid);
        input.value = String(i + 1);
        var key = quizEl("span", "quiz-opt__key", quizOptionLetter(i));
        key.setAttribute("aria-hidden", "true");
        var label_text = quizEl("span", "quiz-opt__text");
        label_text.innerHTML = deps.renderInline(String(ans == null ? "" : ans));
        label.appendChild(input);
        label.appendChild(key);
        label.appendChild(label_text);
        opts.appendChild(label);
        inputs.push(input);
      });
      fieldset.appendChild(opts);
    } else if (qdata.type === "short-answer") {
      var box = quizEl("input", "quiz-text");
      box.type = "text";
      box.setAttribute("name", qid);
      box.setAttribute("autocomplete", "off");
      fieldset.appendChild(box);
      inputs.push(box);
    }
    groups.push(inputs);
    body.appendChild(fieldset);
  });
  form.appendChild(body);

  var foot = quizEl("div", "quiz-card__foot");
  var count = quizEl("p", "quiz-count");
  count.setAttribute("role", "status");
  var pipBox = quizEl("span", "quiz-pips");
  pipBox.setAttribute("aria-hidden", "true");
  // A pip only for a question that can be answered, to match the count text.
  var pips = groups.map(function (g) {
    if (g.length === 0) return null;
    var pip = quizEl("i");
    pipBox.appendChild(pip);
    return pip;
  });
  var countText = quizEl("span");
  count.appendChild(pipBox);
  count.appendChild(countText);
  var actions = quizEl("div", "quiz-actions");
  var skip = quizEl("button", "quiz-btn quiz-btn--quiet", "Skip this quiz");
  skip.type = "button";
  var check = quizEl("button", "quiz-btn quiz-btn--primary", "Check my answers");
  check.type = "submit";
  actions.appendChild(skip);
  actions.appendChild(check);
  var note = quizEl("p", "quiz-note");
  note.setAttribute("role", "status");
  foot.appendChild(count);
  foot.appendChild(actions);
  foot.appendChild(note);
  form.appendChild(foot);

  var waiting = quizEl("div", "quiz-card__waiting");
  waiting.appendChild(quizEl("span", "", "Quiz waiting ·"));
  var cont = quizEl("button", "quiz-btn quiz-btn--quiet", "Continue");
  cont.type = "button";
  cont.setAttribute("aria-label", "Continue quiz: " + heading);
  waiting.appendChild(cont);
  form.appendChild(waiting);

  var folded = false;
  var confirmed = false;
  var answerable = groups.filter(function (g) { return g.length > 0; }).length;

  function refresh() {
    var done = 0;
    groups.forEach(function (g, i) {
      var on = g.length > 0 && quizAnswered(g);
      if (pips[i]) pips[i].className = on ? "on" : "";
      if (on) done++;
    });
    countText.textContent = quizCountText(done, answerable);
    // Any change clears a pending "Check anyway?" so it is judged afresh.
    confirmed = false;
    note.textContent = "";
    check.textContent = "Check my answers";
  }
  form.addEventListener("change", refresh);
  form.addEventListener("input", refresh);
  refresh();

  function setFolded(value) {
    folded = !!value;
    if (folded) form.setAttribute("data-folded", "");
    else form.removeAttribute("data-folded");
    if (deps.onFoldChange) deps.onFoldChange(folded);
    // The button that was clicked is hidden now, so focus goes to its twin.
    if (folded) cont.focus();
    else api.focusFirst();
  }
  skip.addEventListener("click", function () { setFolded(true); });
  cont.addEventListener("click", function () { setFolded(false); });
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    deps.onSubmit();
  });

  var api = {
    form: form,
    isFolded: function () { return folded; },
    isBusy: function () { return check.disabled; },
    setFolded: setFolded,
    // Every field's value, in question order, as the grader is sent them.
    entries: function () { return Array.from(new FormData(form).entries()); },
    setBusy: function (busy) {
      check.disabled = busy;
      skip.disabled = busy;
      form.setAttribute("aria-busy", busy ? "true" : "false");
    },
    focusFirst: function () {
      var first = groups.reduce(function (found, g) { return found || g[0]; }, null);
      if (first && first.focus) first.focus({ preventScroll: true });
    },
    // True when the click should stop: nothing is answered yet, or some
    // questions are blank and the student has not said "anyway".
    holdForBlanks: function () {
      var blank = [];
      groups.forEach(function (g, i) {
        if (g.length > 0 && !quizAnswered(g)) blank.push(i + 1);
      });
      if (answerable > 0 && blank.length === answerable) {
        note.textContent = "Answer at least one question first.";
        return true;
      }
      if (blank.length > 0 && !confirmed) {
        confirmed = true;
        note.textContent = quizBlankPrompt(blank);
        check.textContent = "Check anyway";
        return true;
      }
      return false;
    },
  };
  return api;
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    quizTitleOf, quizHeading, quizOptionLetter, quizCountText, quizBlankPrompt,
    quizResumeTarget, quizQuestionCount, buildQuizCard,
  };
}
