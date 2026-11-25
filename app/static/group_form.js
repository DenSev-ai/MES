/* MES: подсказка о расчётном количестве свободных мест (FR-01, MES-D157).
   Поле «Свободно» остаётся необязательным: пустое значение считается
   на сервере, заполненное сохраняется как введено с предупреждением. */
(function () {
  "use strict";

  var capacity = document.querySelector('input[name="capacity"]');
  var enrolled = document.querySelector('input[name="enrolled"]');
  var free = document.querySelector('input[name="free_seats"]');
  var hint = document.getElementById("free-hint");
  if (!hint || !capacity || !enrolled) {
    return;
  }

  function number(field) {
    var text = (field.value || "").trim();
    if (text === "") {
      return null;
    }
    var value = Number(text);
    return Number.isFinite(value) ? value : null;
  }

  function update() {
    var cap = number(capacity);
    var ent = number(enrolled);
    if (cap === null || ent === null) {
      hint.textContent = "Свободные места: заполните вместимость и занято, чтобы увидеть расчёт.";
      return;
    }
    var calculated = Math.max(0, cap - ent);
    var stated = free ? (free.value || "").trim() : "";
    if (stated === "") {
      hint.textContent = "Свободные места: " + calculated +
        " (рассчитано; оставьте поле пустым, чтобы сохранить расчёт).";
      return;
    }
    hint.textContent = "Расчёт: " + calculated + ". Введено " + stated +
      (Number(stated) === calculated ? "." : " — при сохранении будет предупреждение о расхождении.");
  }

  [capacity, enrolled, free].forEach(function (field) {
    if (field) {
      field.addEventListener("input", update);
    }
  });
  update();
})();
