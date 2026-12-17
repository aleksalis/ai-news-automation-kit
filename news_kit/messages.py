"""Every text a person sees in Telegram, in each supported language.

The language is the `language` setting in config.yaml. Posts are not here: their
language follows the feed, and their labels are in config.yaml.
"""

from __future__ import annotations

TEXTS: dict[str, dict[str, str]] = {
    "en": {
        "approve_button": "Approve",
        "reject_button": "Reject",
        "approved_button": "✅ Approved",
        "rejected_button": "❌ Rejected",
        "approved_answer": "Approved",
        "rejected_answer": "Rejected",
        "decided_answer": "Already decided",
        "outdated_answer": "This message is outdated",
        "description_header": "Description from the feed:",
        "full_text_note": "Written from the full article: check it against the link.",
        "fact_ok": "Fact check: passed, {total} of {total} claims found in the {where}",
        "fact_doubt": (
            "Fact check: doubt, {unconfirmed} of {total} claims not confirmed: {problems}"
        ),
        "fact_unavailable": "Fact check: unavailable",
        "fact_in_article": "article",
        "fact_in_text": "text",
        "fact_summary_only": "Checked against the feed summary only.",
        "state_reset_notice": (
            "The state file was damaged and has been recreated. Drafts that were "
            "waiting for a decision may be lost, and old buttons may not work."
        ),
        "connected_notice": "The bot is connected to this chat.",
        "run_failed_notice": (
            "The scheduled news run failed or was stopped: {url}\n"
            "Do not rely on GitHub emails about failures, they may not arrive. "
            "Look at the Actions page from time to time."
        ),
        "state_not_saved_notice": (
            "The state was NOT saved after publishing, so the next run may "
            "publish the same posts again. Do not start a run; check the channel "
            "and see docs/scheduled-run.md."
        ),
        "lost_approved_notice": (
            "These approved posts were not published for 14 days and were "
            "removed from the queue:"
        ),
        "publish_unknown_notice": (
            "It is not known whether a post reached the channel. Look at the "
            "channel: {link}\nEntry {id}. If the post is there, run: "
            "python -m news_kit --mark-published {id}\nIf it is not there, run: "
            "python -m news_kit --retry-publish {id}\nWith GitHub Actions: "
            "start the workflow by hand and put the id into the field "
            "mark_published or retry_publish instead."
        ),
    },
    "ru": {
        "approve_button": "Одобрить",
        "reject_button": "Отклонить",
        "approved_button": "✅ Одобрено",
        "rejected_button": "❌ Отклонено",
        "approved_answer": "Одобрено",
        "rejected_answer": "Отклонено",
        "decided_answer": "Решение уже принято",
        "outdated_answer": "Это сообщение устарело",
        "description_header": "Описание из ленты:",
        "full_text_note": "Написано по полному тексту статьи: сверьте по ссылке.",
        "fact_ok": (
            "Проверка фактов: пройдена, подтверждено {where} утверждений: "
            "{total} из {total}"
        ),
        "fact_doubt": (
            "Проверка фактов: есть сомнения, не подтверждено утверждений: "
            "{unconfirmed} из {total}: {problems}"
        ),
        "fact_unavailable": "Проверка фактов: недоступна",
        "fact_in_article": "статьёй",
        "fact_in_text": "текстом",
        "fact_summary_only": "Проверено только по краткому описанию из ленты.",
        "state_reset_notice": (
            "Файл состояния был повреждён и создан заново. Черновики, ждавшие "
            "решения, могли потеряться, а старые кнопки могут не работать."
        ),
        "connected_notice": "Бот подключён к этому чату.",
        "run_failed_notice": (
            "Запуск по расписанию завершился с ошибкой или был остановлен: {url}\n"
            "Не полагайтесь на письма GitHub об ошибках: они могут не прийти. "
            "Время от времени открывайте страницу Actions."
        ),
        "state_not_saved_notice": (
            "Состояние НЕ сохранено после публикации: следующий запуск может "
            "опубликовать те же посты ещё раз. Не запускайте его; проверьте канал "
            "и откройте docs/scheduled-run.md."
        ),
        "lost_approved_notice": (
            "Эти одобренные посты не публиковались 14 дней и удалены из очереди:"
        ),
        "publish_unknown_notice": (
            "Неизвестно, дошёл ли пост до канала. Проверьте канал: {link}\n"
            "Номер записи: {id}. Если пост там есть, выполните: "
            "python -m news_kit --mark-published {id}\nЕсли поста нет, выполните: "
            "python -m news_kit --retry-publish {id}\nЕсли работает GitHub "
            "Actions: вместо этого запустите workflow вручную и впишите номер в "
            "поле mark_published или retry_publish."
        ),
    },
}
