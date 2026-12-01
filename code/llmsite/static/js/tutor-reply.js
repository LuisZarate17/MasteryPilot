// How a tutor reply is laid out in a chat bubble. The tutor is told to close a
// reply that used curriculum with "This is covered in <file>."; that sentence
// becomes a small chip under the bubble, and the question the student has to
// answer gets its own paragraph so it is not buried mid-text.

// Only a closing sentence counts, and only for a file name that looks like
// curriculum. The name may not run across sentences (". " inside it). Other
// phrasings are left alone.
var TUTOR_CITATION = /^This is covered in\s+((?:(?!\.\s)[^\n])+?\.(?:md|txt|pdf|json|docx))\.?\s*$/i;

function splitCitation(text) {
  if (typeof text !== "string" || !text.trim()) return { body: text, source: null };
  var none = { body: text, source: null };
  var clean = text.replace(/\r\n?/g, "\n");
  // Matched from the last "This is covered in" only: from an earlier one the
  // name would swallow everything up to the final file name.
  var phrase = /this is covered in/gi;
  var at = -1;
  var found;
  while ((found = phrase.exec(clean)) !== null) at = found.index;
  if (at < 0) return none;
  // It has to start a sentence: "Since this is covered in a.md." is not a citation.
  if (!/(?:^\s*|[.!?]\s+|\n\s*)$/.test(clean.slice(0, at))) return none;
  var match = TUTOR_CITATION.exec(clean.slice(at));
  if (!match) return none;
  var body = clean.slice(0, at).replace(/\s+$/, "");
  // A reply that is only the citation would leave an empty bubble.
  if (!body.trim()) return none;
  return { body: body, source: match[1].trim() };
}

// Put the closing question in its own paragraph when the reply ends with a
// plain one-line paragraph of "feedback. Question?". Anything else (lists,
// headings, quotes, code, math blocks, no earlier sentence) is returned as is.
function separateFinalQuestion(markdown) {
  if (typeof markdown !== "string") return markdown;
  var text = markdown.replace(/\r\n?/g, "\n");
  var cut = text.lastIndexOf("\n\n");
  var head = cut >= 0 ? text.slice(0, cut + 2) : "";
  var last = cut >= 0 ? text.slice(cut + 2) : text;
  var para = last.trim();
  if (!para || para.indexOf("\n") !== -1) return markdown;
  if (/^(?:[-*+]|\d+[.)])(?:\s|$)/.test(para)) return markdown;
  if (/^(?:#|>|```|~~~|\$\$)/.test(para)) return markdown;
  if (!/\?$/.test(para)) return markdown;

  // An odd number of fence lines before this paragraph means it is inside code.
  var fences = head.split("\n").filter(function (line) {
    return /^\s*(?:```|~~~)/.test(line);
  }).length;
  if (fences % 2 === 1) return markdown;

  // Look for boundaries on a copy where inline code and math are blanked out,
  // so a ". " inside `code` or $math$ never counts. An unclosed "$" is no span.
  var masked = para.replace(/`[^`]*`|\$\$[\s\S]+?\$\$|\$[^$]+?\$/g, function (span) {
    return new Array(span.length + 1).join("_");
  });

  // The last boundary is the start of the final sentence. "0.5" and "x.y" have
  // no whitespace after the dot, so they never count.
  var boundary = /[.!?]\s+(?=\S)/g;
  var hit = null;
  var m;
  while ((m = boundary.exec(masked)) !== null) hit = m;
  if (!hit) return markdown;

  var split = para.slice(0, hit.index + 1) + "\n\n" + para.slice(hit.index + hit[0].length);
  return head + last.replace(para, function () { return split; });
}

// Emphasise the question when the reply ends on a paragraph asking one.
function markQuestion(bubbleEl) {
  var last = bubbleEl && bubbleEl.lastElementChild;
  if (last && last.tagName === "P" && /\?$/.test(last.textContent.trim())) {
    last.classList.add("tutor-ask");
  }
}

// The file name is model output: it only ever goes in through textContent.
function citationChip(source) {
  var svgNs = "http://www.w3.org/2000/svg";
  var chip = document.createElement("div");
  chip.className = "tutor-cite";
  chip.title = source;

  var icon = document.createElementNS(svgNs, "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("width", "16");
  icon.setAttribute("height", "16");
  icon.setAttribute("fill", "none");
  icon.setAttribute("stroke", "currentColor");
  icon.setAttribute("stroke-width", "2");
  icon.setAttribute("stroke-linecap", "round");
  icon.setAttribute("stroke-linejoin", "round");
  icon.setAttribute("aria-hidden", "true");
  ["M4 19.5A2.5 2.5 0 0 1 6.5 17H20", "M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"].forEach(function (d) {
    var path = document.createElementNS(svgNs, "path");
    path.setAttribute("d", d);
    icon.appendChild(path);
  });
  chip.appendChild(icon);

  var label = document.createElement("span");
  label.appendChild(document.createTextNode("From your class materials: "));
  var name = document.createElement("b");
  name.textContent = source;
  label.appendChild(name);
  chip.appendChild(label);
  return chip;
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { splitCitation, separateFinalQuestion, markQuestion, citationChip };
}
