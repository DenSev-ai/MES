"use strict";

/*
 * Нумерация обязательных полей и пояснения по правой кнопке мыши.
 * Текст пояснения берётся из атрибута data-hint, поэтому в разметке нет
 * встроенных скриптов (CSP: script-src 'self').
 */
(function () {
  var popup = null;

  function closePopup() {
    if (popup) {
      popup.remove();
      popup = null;
    }
  }

  function showPopup(text, x, y) {
    closePopup();
    popup = document.createElement("div");
    popup.className = "field-help-popup";
    popup.setAttribute("role", "tooltip");
    popup.textContent = text;
    document.body.appendChild(popup);
    var rect = popup.getBoundingClientRect();
    var left = Math.min(x, window.innerWidth - rect.width - 12);
    var top = y + 12;
    if (top + rect.height > window.innerHeight - 8) {
      top = Math.max(8, y - rect.height - 12);
    }
    popup.style.left = Math.max(8, left) + "px";
    popup.style.top = Math.max(8, top) + "px";
  }

  function attach(field, hint, mark) {
    function show(event) {
      event.preventDefault();
      event.stopPropagation();
      showPopup(hint, event.clientX, event.clientY);
    }
    field.addEventListener("contextmenu", show);
    if (mark) {
      // Левый клик по знаку «?» тоже показывает пояснение и не передаёт
      // клик подписи, чтобы браузер не открывал автозаполнение поля.
      mark.addEventListener("click", show);
      mark.addEventListener("contextmenu", show);
    }
  }

  function decorate(form) {
    var counter = 0;
    var fields = form.querySelectorAll("input[required], select[required], textarea[required]");
    Array.prototype.forEach.call(fields, function (field) {
      var hint = field.getAttribute("data-hint");
      if (!hint) {
        return;
      }
      counter += 1;
      var label = field.closest("label");
      var holder = label || field.parentNode;

      var number = document.createElement("span");
      number.className = "field-number";
      number.textContent = counter + ".";
      if (label) {
        holder.insertBefore(number, holder.firstChild);
      } else {
        holder.insertBefore(number, field);
      }

      var mark = document.createElement("span");
      mark.className = "field-help-mark";
      mark.textContent = "?";
      mark.setAttribute("role", "button");
      mark.setAttribute("tabindex", "0");
      mark.setAttribute("aria-label", "Пояснение к полю");
      if (label) {
        label.insertBefore(mark, field);
      } else {
        field.insertAdjacentElement("afterend", mark);
      }
      attach(field, hint, mark);
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    Array.prototype.forEach.call(document.querySelectorAll("form"), decorate);
  });

  document.addEventListener("click", closePopup);
  document.addEventListener("contextmenu", function (event) {
    if (!event.defaultPrevented) {
      closePopup();
    }
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      closePopup();
    }
  });
})();
