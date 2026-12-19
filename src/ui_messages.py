"""Translate persisted diagnostic/review text only at the presentation boundary."""

from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP

# These source strings remain unchanged in parser results and project metadata.
_MESSAGES = (
    QT_TRANSLATE_NOOP("StoredMessage", "Не закрыта конструкция £...£."),
    QT_TRANSLATE_NOOP("StoredMessage", "Не закрыта конструкция $...$."),
    QT_TRANSLATE_NOOP("StoredMessage", "Не закрыта конструкция [...]."),
    QT_TRANSLATE_NOOP("StoredMessage", "Закрывающая ] без открывающей [."),
    QT_TRANSLATE_NOOP("StoredMessage", "Нет закрывающей кавычки текста локализации."),
    QT_TRANSLATE_NOOP("StoredMessage", "Не удалось распознать запись локализации."),
    QT_TRANSLATE_NOOP("StoredMessage", "Некорректный языковой заголовок."),
    QT_TRANSLATE_NOOP("StoredMessage", 'Повреждённая запись; ожидается key:0 "Text".'),
    QT_TRANSLATE_NOOP("StoredMessage", "Нераспознанная строка локализации."),
    QT_TRANSLATE_NOOP("StoredMessage", "Низкая уверенность совпадения"),
    QT_TRANSLATE_NOOP("StoredMessage", "Несколько близких кандидатов"),
    QT_TRANSLATE_NOOP("StoredMessage", "Несколько новых ключей претендуют на одну запись"),
    QT_TRANSLATE_NOOP("StoredMessage", "Несколько вхождений ключа требуют сопоставления"),
    QT_TRANSLATE_NOOP("StoredMessage", "Неоднозначное соответствие вхождений одного ключа"),
    QT_TRANSLATE_NOOP("StoredMessage", "Неоднозначное восстановление архивных вхождений"),
    QT_TRANSLATE_NOOP("StoredMessage", "Вернувшийся ключ — текст сильно изменён"),
    QT_TRANSLATE_NOOP("StoredMessage", "Возможное возвращение удалённой записи: несколько записей с этим ключом"),
    QT_TRANSLATE_NOOP("StoredMessage", "Возможное возвращение удалённой записи"),
    QT_TRANSLATE_NOOP("StoredMessage", "Найден прежний перевод, соответствие исходнику не проверено"),
    QT_TRANSLATE_NOOP("StoredMessage", "Прежний английский исходник отсутствует"),
    QT_TRANSLATE_NOOP("StoredMessage", "Новый ключ встречается несколько раз"),
    QT_TRANSLATE_NOOP("StoredMessage", "Есть другие варианты сопоставления"),
    QT_TRANSLATE_NOOP("StoredMessage", "В архивной записи нет перевода для автоматического восстановления"),
    QT_TRANSLATE_NOOP("StoredMessage", "Соответствие EN и RU при импорте неоднозначно; перевод сохранён без подтверждённого исходника."),
    QT_TRANSLATE_NOOP("StoredMessage", "RU-вхождение не сопоставлено с текущим EN и сохранено в архиве без потери перевода и комментария."),
)

_READ_ERROR = QT_TRANSLATE_NOOP("StoredMessage", "Не удалось прочитать диагностику снимка: {0}")
_DUPLICATE = QT_TRANSLATE_NOOP("StoredMessage", "Ключ встречается {0} раз. Первое вхождение: {1}:{2}.")

# Keep historical diagnostic payloads intact; only their display is neutral.
_IMPORT_DISPLAY_MESSAGES = {
    "Соответствие EN и RU при импорте неоднозначно; перевод сохранён без подтверждённого исходника.":
        QT_TRANSLATE_NOOP("StoredMessage", "Не удалось однозначно сопоставить импортированный перевод с исходным текстом. Перевод сохранён без подтверждённого исходного текста."),
    "RU-вхождение не сопоставлено с текущим EN и сохранено в архиве без потери перевода и комментария.":
        QT_TRANSLATE_NOOP("StoredMessage", "Не удалось сопоставить запись перевода с текущим исходным текстом. Перевод и комментарий сохранены в архиве."),
    "Соответствие EN и перевода при импорте неоднозначно; перевод сохранён без подтверждённого исходника.":
        QT_TRANSLATE_NOOP("StoredMessage", "Не удалось однозначно сопоставить импортированный перевод с исходным текстом. Перевод сохранён без подтверждённого исходного текста."),
    "Вхождение перевода не сопоставлено с текущим EN и сохранено в архиве без потери перевода и комментария.":
        QT_TRANSLATE_NOOP("StoredMessage", "Не удалось сопоставить запись перевода с текущим исходным текстом. Перевод и комментарий сохранены в архиве."),
    "Не закрыта конструкция £...£.": QT_TRANSLATE_NOOP("StoredMessage", "Не найден закрывающий символ £."),
    "Не закрыта конструкция $...$.": QT_TRANSLATE_NOOP("StoredMessage", "Не найден закрывающий символ $."),
    "Не закрыта конструкция [...].": QT_TRANSLATE_NOOP("StoredMessage", "Не найдена закрывающая скобка ]."),
    "Неоднозначное соответствие вхождений одного ключа": QT_TRANSLATE_NOOP("StoredMessage", "Не удалось подобрать прежнюю запись"),
    "Несколько вхождений ключа требуют сопоставления": QT_TRANSLATE_NOOP("StoredMessage", "Ключ повторяется"),
    "Новый ключ встречается несколько раз": QT_TRANSLATE_NOOP("StoredMessage", "Ключ повторяется"),
    "Несколько близких кандидатов": QT_TRANSLATE_NOOP("StoredMessage", "Найдено несколько подходящих записей"),
    "Низкая уверенность совпадения": QT_TRANSLATE_NOOP("StoredMessage", "Нужно проверить соответствие"),
    "Несколько новых ключей претендуют на одну запись": QT_TRANSLATE_NOOP("StoredMessage", "Одна прежняя запись подходит нескольким новым"),
    "Неоднозначное восстановление архивных вхождений": QT_TRANSLATE_NOOP("StoredMessage", "Не удалось выбрать запись из архива"),
    "Прежний английский исходник отсутствует": QT_TRANSLATE_NOOP("StoredMessage", "Прежний исходный текст неизвестен"),
    "Небезопасный путь очистки snapshot": QT_TRANSLATE_NOOP("StoredMessage", "Нельзя безопасно удалить сохранённую копию исходных файлов"),
    "В snapshot обнаружена ссылка; очистка остановлена": QT_TRANSLATE_NOOP("StoredMessage", "В сохранённой копии исходных файлов обнаружена ссылка на файл или папку; очистка остановлена"),
}


def stored_message(text):
    text = _IMPORT_DISPLAY_MESSAGES.get(text, text)
    # Older diagnostics already contain formatted Russian messages. Recover
    # only their known presentation parameters; never modify the stored value.
    prefix = _READ_ERROR.split("{0}", 1)[0]
    if text.startswith(prefix):
        return QCoreApplication.translate("StoredMessage", "Не удалось прочитать результаты проверки сохранённых исходных файлов: {0}").format(text[len(prefix):])
    prefix, rest = _DUPLICATE.split("{0}", 1)
    separator = rest.split("{1}", 1)[0]
    if text.startswith(prefix) and text.endswith("."):
        count, found, location = text[len(prefix):-1].partition(separator)
        file, colon, line = location.rpartition(":")
        if found and count.isdigit() and colon and line.isdigit():
            return QCoreApplication.translate("StoredMessage", "Повторений ключа: {0}. Первое вхождение: {1}:{2}.").format(count, file, line)
    return QCoreApplication.translate("StoredMessage", text)
