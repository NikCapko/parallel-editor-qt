#!/usr/bin/env python3
"""
Parallel Markdown Editor
Редактор для параллельного перевода с синхронизацией по абзацам.
Файлы: .en.md (оригинал, слева) и .ru.md (перевод, справа)

Синхронизация прокрутки — рабочий алгоритм:
  клик по строке → выделить только её → выровнять парный абзац на другой стороне.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import (
    QEvent,
    QFileSystemWatcher,
    QPoint,
    QRect,
    QSettings,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QDesktopServices,
    QFileOpenEvent,
    QFont,
    QKeySequence,
    QPainter,
    QPalette,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSpinBox,
    QStatusBar,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from collapsible_widget import CollapsibleWidget
from export_parallel import export_file
from structure_checker import (
    ProblemType,
    StructureChecker,
    StructureCheckThread,
    StructureProblem,
)
from structure_panel import StructurePanel
from text_corrector import normalize_text


class NumberBar(QWidget):
    """Панель номеров строк."""

    def __init__(self, editor: "CodeEditor"):
        super().__init__(editor)
        self.editor = editor
        self._theme = "light"
        self._apply_theme()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._apply_theme()

    def _apply_theme(self) -> None:
        if self._theme == "dark":
            self.setStyleSheet("background-color: #252526;")
        else:
            self.setStyleSheet("background-color: #f0f0f0;")
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        if self._theme == "dark":
            bg = QColor("#252526")
            fg = QColor("#858585")
        else:
            bg = QColor("#f0f0f0")
            fg = QColor("#888888")
        painter.fillRect(event.rect(), bg)
        painter.setFont(self.editor.font())
        painter.setPen(fg)

        block = self.editor.firstVisibleBlock()
        offset = self.editor.contentOffset()
        block_rect = self.editor.blockBoundingGeometry(block).translated(offset)
        top = int(block_rect.top())
        line_height = self.editor.fontMetrics().height()
        block_number = block.blockNumber() + 1

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and top + line_height >= event.rect().top():
                painter.drawText(
                    0,
                    top,
                    self.width() - 4,
                    line_height,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    str(block_number),
                )
            block = block.next()
            if block.isValid():
                block_rect = self.editor.blockBoundingGeometry(block).translated(offset)
                top = int(block_rect.top())
            block_number += 1


class MarkdownHighlighter(QSyntaxHighlighter):
    def __init__(self, editor: "CodeEditor"):
        super().__init__(editor.document())
        self.editor = editor
        self.prev_block_number = -1

        base_pt = self.editor.font().pointSize() or 11
        self._heading_deltas = {1: 8, 2: 6, 3: 4, 4: 2, 5: 1, 6: 0}
        self.heading_fmts = {}
        for level, delta in self._heading_deltas.items():
            fmt = QTextCharFormat()
            fmt.setFontWeight(QFont.Weight.Bold)
            fmt.setFontPointSize(base_pt + delta)
            self.heading_fmts[level] = fmt

        self.bold_italic_fmt = QTextCharFormat()
        self.bold_italic_fmt.setFontWeight(QFont.Weight.Bold)
        self.bold_italic_fmt.setFontItalic(True)

        self.bold_fmt = QTextCharFormat()
        self.bold_fmt.setFontWeight(QFont.Weight.Bold)

        self.italic_fmt = QTextCharFormat()
        self.italic_fmt.setFontItalic(True)

        self.code_fmt = QTextCharFormat()
        self.code_fmt.setFontFamily("Consolas")

        self.link_fmt = QTextCharFormat()
        self.link_fmt.setUnderlineStyle(QTextCharFormat.UnderlineStyle.SingleUnderline)

        self.active_fmt = QTextCharFormat()

        self.rules = [
            (re.compile(r"^#{1,6}\s.+$"), "heading"),
            (re.compile(r"\*\*\*(.+?)\*\*\*"), "bold_italic"),
            (re.compile(r"\*\*(.+?)\*\*"), "bold"),
            (re.compile(r"(?<!\*)\*([^*]+?)\*(?!\*)"), "italic"),
            (re.compile(r"`([^`]+)`"), "code"),
            (re.compile(r"\[([^\]]+)\]\(([^)]+)\)"), "link"),
        ]
        self._theme = "light"
        self._apply_theme_colors()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._apply_theme_colors()
        self.rehighlight()

    def set_base_font_size(self, size: int) -> None:
        for level, delta in self._heading_deltas.items():
            self.heading_fmts[level].setFontPointSize(size + delta)
        self.rehighlight()

    def _apply_theme_colors(self) -> None:
        if self._theme == "dark":
            heading_color = QColor("#569cd6")
            code_color = QColor("#ce9178")
            link_color = QColor("#4ec9b0")
            active_bg = QColor("#3a3d41")
        else:
            heading_color = QColor("#0066cc")
            code_color = QColor("#cc0000")
            link_color = QColor("#0066cc")
            active_bg = QColor("#fffacd")

        for level in self.heading_fmts:
            self.heading_fmts[level].setForeground(heading_color)

        self.code_fmt.setForeground(code_color)
        self.link_fmt.setForeground(link_color)
        self.active_fmt.setBackground(active_bg)

    def highlightBlock(self, text: str) -> None:
        is_active = (
            self.currentBlock().blockNumber()
            == self.editor.textCursor().block().blockNumber()
        )
        n = len(text)
        formats: list = [None] * n

        for pattern, fmt_name in self.rules:
            for match in pattern.finditer(text):
                if fmt_name == "heading":
                    # уровень по числу # в начале строки
                    level = 0
                    for ch in text:
                        if ch == "#":
                            level += 1
                        else:
                            break
                    level = max(1, min(6, level))
                    fmt = self.heading_fmts.get(level, self.heading_fmts[6])
                    start, end = match.start(), match.end()
                elif fmt_name == "bold_italic":
                    fmt = self.bold_italic_fmt
                    start, end = match.start() + 3, match.end() - 3
                elif fmt_name == "bold":
                    fmt = self.bold_fmt
                    start, end = match.start() + 2, match.end() - 2
                elif fmt_name in ("italic", "code"):
                    fmt = getattr(self, f"{fmt_name}_fmt")
                    start, end = match.start() + 1, match.end() - 1
                else:
                    fmt = getattr(self, f"{fmt_name}_fmt")
                    start, end = match.start(), match.end()

                for i in range(max(0, start), min(n, end)):
                    formats[i] = fmt

        # фон активной строки
        if is_active:
            for i in range(n):
                if formats[i] is None:
                    formats[i] = self.active_fmt
                else:
                    combined = QTextCharFormat(formats[i])
                    combined.setBackground(self.active_fmt.background())
                    formats[i] = combined

        # применить подряд идущие одинаковые форматы
        i = 0
        while i < n:
            if formats[i] is not None:
                j = i
                while j < n and formats[j] is not None and formats[j] == formats[i]:
                    j += 1
                self.setFormat(i, j - i, formats[i])
                i = j
            else:
                i += 1


class HeadingOutline(QListWidget):
    """Боковой список markdown-заголовков (# … ######) для навигации."""

    heading_activated = Signal(int)  # position в документе

    _ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
    _BOLD_HEADING_RE = re.compile(
        r"^(?<!\*)\*\*(?!\*)(?P<bold_text>.+?)(?<!\*)\*\*(?!\*)$", re.MULTILINE
    )

    def __init__(self, side: str = "left", parent=None):
        super().__init__(parent)
        self._side = side  # left | right — только для стиля
        self._headings: list[tuple[int, int, str]] = []  # (pos, level, title)
        self._updating = False
        self.setMinimumWidth(200)
        self.setMaximumWidth(200)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        self._theme = "light"
        self._apply_theme()
        self.itemClicked.connect(self._on_item_clicked)

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._apply_theme()

    def _apply_theme(self) -> None:
        if self._theme == "dark":
            self.setStyleSheet(
                """
                    QListWidget {
                        background: #252526;
                        border: 1px solid #3c3c3c;
                        font-size: 12px;
                        outline: none;
                    }
                    QListWidget::item {
                        padding: 3px 6px;
                        color: #cccccc;
                    }
                    QListWidget::item:selected {
                        background: #094771;
                        color: white;
                    }
                    """
            )
        else:
            self.setStyleSheet(
                """
                    QListWidget {
                        background: #fafafa;
                        border: 1px solid #e0e0e0;
                        font-size: 12px;
                        outline: none;
                    }
                    QListWidget::item {
                        padding: 3px 6px;
                        color: #333;
                    }
                    QListWidget::item:selected {
                        background: #1a73e8;
                        color: white;
                    }
                    """
            )

    def rebuild(self, text: str) -> None:
        """Пересобрать список заголовков из текста документа."""
        # Собрать новые заголовки
        new_headings: list[tuple[int, int, str]] = []

        def _iter_headings(text):
            for m in self._ATX_HEADING_RE.finditer(text):
                yield m.start(), len(m.group(1)), m.group(2)
            for m in self._BOLD_HEADING_RE.finditer(text):
                yield m.start(), 4, m.group(1)

        for pos, level, title in sorted(_iter_headings(text), key=lambda t: t[0]):
            title = title.strip()
            title = re.sub(r"\*\*(.+?)\*\*", r"\1", title)
            title = re.sub(r"`([^`]+)`", r"\1", title)
            new_headings.append((pos, level, title))

        # Сравнить с предыдущими заголовками
        if new_headings == self._headings:
            # Заголовки не изменились — не пересобирать
            return

        # Запомнить текущий выбранный элемент (по позиции в документе)
        selected_pos = None
        current_item = self.currentItem()
        if current_item is not None:
            selected_pos = current_item.data(Qt.ItemDataRole.UserRole)

        # Пересобрать список
        self._updating = True
        self.clear()
        self._headings = new_headings

        for pos, level, title in self._headings:
            indent = "    " * (level - 2)
            item = QListWidgetItem(f"{indent}{title}")
            item.setData(Qt.ItemDataRole.UserRole, pos)
            item.setToolTip(title)
            self.addItem(item)

        # Восстановить выбор
        if selected_pos is not None:
            # Найти заголовок с ближайшей позицией
            best_idx = -1
            best_diff = float("inf")
            for i, (hpos, _level, _title) in enumerate(self._headings):
                diff = abs(hpos - selected_pos)
                if diff < best_diff:
                    best_diff = diff
                    best_idx = i

            if best_idx >= 0:
                self.setCurrentRow(best_idx)
                item = self.item(best_idx)
                if item is not None:
                    # Центрировать элемент
                    self.scrollToItem(
                        item, QAbstractItemView.ScrollHint.PositionAtCenter
                    )

        self._updating = False

    def highlight_for_position(self, pos: int) -> None:
        """Подсветить заголовок, в чьей зоне находится курсор (последний с pos_h <= pos)."""
        if not self._headings:
            self.clearSelection()
            return
        active = -1
        for i, (hpos, _level, _title) in enumerate(self._headings):
            if hpos <= pos:
                active = i
            else:
                break
        self._updating = True
        if active < 0:
            self.clearSelection()
        else:
            self.setCurrentRow(active)
            item = self.item(active)
            if item is not None:
                # Проверить, виден ли элемент в viewport
                index = self.indexFromItem(item)
                item_rect = self.visualRect(index)
                viewport_rect = self.viewport().rect()

                # Элемент виден, если его верх и низ в пределах viewport
                is_visible = (
                    item_rect.top() >= viewport_rect.top()
                    and item_rect.bottom() <= viewport_rect.bottom()
                )

                if not is_visible:
                    # Центрировать элемент в viewport
                    self.scrollToItem(
                        item, QAbstractItemView.ScrollHint.PositionAtCenter
                    )

        self._updating = False

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        if self._updating:
            return
        pos = item.data(Qt.ItemDataRole.UserRole)
        if pos is not None:
            self.heading_activated.emit(int(pos))


class CodeEditor(QPlainTextEdit):
    """Редактор с номерами строк; синхронизация только по клику мыши."""

    paragraph_clicked = Signal(int, int, bool)  # editor_idx, pos, do_scroll

    def __init__(self, editor_idx: int = 0):
        super().__init__()
        self.editor_idx = editor_idx
        self._syncing = False
        self._mouse_click = False
        self._keyboard_nav = False
        self._is_typing = False

        # Цвета подсветки поиска (зависят от темы)
        self._search_all_color = QColor("#fff59d")
        self._search_current_bg = QColor("#ff9800")
        self._search_current_fg = QColor("#000000")

        self.number_bar = NumberBar(self)
        self.highlighter = MarkdownHighlighter(self)

        font = QFont("Consolas", 11)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.setFont(font)

        self.cursorPositionChanged.connect(self._on_cursor_changed)
        self.blockCountChanged.connect(self._update_number_bar_width)
        self.updateRequest.connect(self._update_number_bar)
        self._update_number_bar_width()

    def set_theme(self, theme: str) -> None:
        self.number_bar.set_theme(theme)
        self.highlighter.set_theme(theme)

        # Цвета подсветки поиска для разных тем
        if theme == "dark":
            self._search_all_color = QColor("#554b00")  # тёмно-жёлтый
            self._search_current_bg = QColor("#d97706")  # оранжевый
            self._search_current_fg = QColor("#ffffff")  # белый текст
        else:
            self._search_all_color = QColor("#fff59d")  # светло-жёлтый
            self._search_current_bg = QColor("#ff9800")  # оранжевый
            self._search_current_fg = QColor("#000000")  # чёрный текст

    def set_font_size(self, size: int) -> None:
        font = self.font()
        font.setPointSize(size)
        self.setFont(font)
        self._update_number_bar_width()
        self.highlighter.set_base_font_size(size)

    def capture_cursor_state(self) -> dict:
        """Запомнить курсор: позицию, блок, столбец и высоту на экране."""
        cursor = self.textCursor()
        block = cursor.block()
        return {
            "pos": cursor.position(),
            "block": block.blockNumber(),
            "block_text": block.text(),
            "column": cursor.columnNumber(),
            "y": self.cursorRect(cursor).top(),
        }

    def restore_cursor_state(self, state: dict) -> None:
        """Восстановить курсор по тексту блока и вернуть строку на ту же высоту.

        Позиция в символах после правки текста «съезжает», поэтому надёжнее
        искать блок по содержимому и восстанавливать столбец внутри него.
        """
        if not state:
            return

        text = str(state.get("block_text", ""))
        block_num = int(state.get("block", 0) or 0)
        column = int(state.get("column", 0) or 0)

        doc = self.document()
        target_block = doc.findBlockByNumber(block_num)
        if target_block.text() != text and text:
            # Сначала точное совпадение, затем — без крайних пробелов.
            target_block = self._find_block_by_text(
                text, block_num
            ) or self._find_block_by_text(
                text.strip(), block_num, strip=True
            ) or target_block

        if target_block.isValid():
            column = max(0, min(column, target_block.length() - 1))
            cursor = QTextCursor(target_block)
            cursor.setPosition(target_block.position() + column)
        else:
            cursor = self.textCursor()
            pos = int(state.get("pos", 0) or 0)
            cursor.setPosition(max(0, min(pos, len(self.toPlainText()))))

        self.setTextCursor(cursor)

        if "y" in state:
            self.scroll_cursor_to_y(cursor, int(state.get("y", 0) or 0))

    def _find_block_by_text(self, text: str, near_block: int, strip: bool = False):
        """Найти блок с указанным текстом, ближайший к near_block."""
        best = None
        best_dist = None
        block = self.document().begin()
        number = 0
        while block.isValid():
            block_text = block.text().strip() if strip else block.text()
            if block_text == text:
                dist = abs(number - near_block)
                if best_dist is None or dist < best_dist:
                    best = block
                    best_dist = dist
            block = block.next()
            number += 1
        return best

    def scroll_cursor_to_y(self, cursor, target_y: int) -> None:
        """Прокрутить так, чтобы строка курсора была на target_y от верха viewport."""
        line_height = self.cursorRect(cursor).height() or self.fontMetrics().height()
        if line_height <= 0:
            return
        max_y = self.viewport().height() - line_height
        if max_y > 0:
            target_y = max(0, min(target_y, max_y))
        delta = self.cursorRect(cursor).top() - target_y
        if abs(delta) < 2:
            return
        scrollbar = self.verticalScrollBar()
        # Значение скроллбара QPlainTextEdit измеряется в строках.
        units = int(round(delta / line_height))
        if units == 0:
            units = 1 if delta > 0 else -1
        new_value = max(
            scrollbar.minimum(), min(scrollbar.value() + units, scrollbar.maximum())
        )
        scrollbar.setValue(new_value)

    def mousePressEvent(self, event):
        self._mouse_click = True
        super().mousePressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cr = self.contentsRect()
        self.number_bar.setGeometry(
            QRect(cr.left(), cr.top(), self.number_bar.width(), cr.height())
        )

    def _update_number_bar_width(self, _=None):
        digits = len(str(max(1, self.blockCount())))
        width = self.fontMetrics().horizontalAdvance("9") * (digits + 1) + 10
        self.number_bar.setFixedWidth(width)
        self.setViewportMargins(width, 0, 0, 0)
        cr = self.contentsRect()
        self.number_bar.setGeometry(QRect(cr.left(), cr.top(), width, cr.height()))

    def _update_number_bar(self, rect, dy):
        if dy:
            self.number_bar.scroll(0, dy)
        else:
            self.number_bar.update(0, rect.y(), self.number_bar.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_number_bar_width()

    def _on_cursor_changed(self):
        cursor = self.textCursor()
        current_block = cursor.block()
        current_block_num = current_block.blockNumber()

        # Перерисовывать только при смене блока (а не при каждом движении курсора)
        if self.highlighter.prev_block_number != current_block_num:
            if self.highlighter.prev_block_number >= 0:
                prev_block = self.document().findBlockByNumber(
                    self.highlighter.prev_block_number
                )
                if prev_block.isValid():
                    self.highlighter.rehighlightBlock(prev_block)
            self.highlighter.rehighlightBlock(current_block)
            self.highlighter.prev_block_number = current_block_num

        if not self._syncing:
            pos = self.textCursor().position()
            do_scroll = (
                self._mouse_click or self._keyboard_nav
            ) and not self._is_typing
            self._mouse_click = False
            self._keyboard_nav = False
            self._is_typing = False
            self.paragraph_clicked.emit(self.editor_idx, pos, do_scroll)
            self.paragraph_clicked.emit(self.editor_idx, pos, do_scroll)

    def keyPressEvent(self, event):
        mods = event.modifiers()
        key = event.key()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)

        nav_keys = {
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_Left,
            Qt.Key.Key_Right,
            Qt.Key.Key_PageUp,
            Qt.Key.Key_PageDown,
            Qt.Key.Key_Home,
            Qt.Key.Key_End,
        }

        # Определяем тип действия для флагов
        if key in nav_keys:
            self._keyboard_nav = True
            self._is_typing = False
        elif ctrl:
            # Ctrl-комбинации (форматирование) — не набор текста
            self._is_typing = False
            self._keyboard_nav = False
        elif key in (
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Backspace,
            Qt.Key.Key_Delete,
        ):
            self._is_typing = False
            self._keyboard_nav = False
        elif len(event.text()) > 0 and not event.text().isspace():
            # Обычный ввод символа
            self._is_typing = True
            self._keyboard_nav = False
        else:
            self._is_typing = False
            self._keyboard_nav = False

        # --- Горячие клавиши форматирования ---
        if ctrl and not shift and key == Qt.Key.Key_B:
            self.format_line("bold")
            return
        if ctrl and not shift and key == Qt.Key.Key_I:
            self.format_line("italic")
            return
        if ctrl and shift and key == Qt.Key.Key_B:
            self.format_line("bold_italic")
            return
        if ctrl and key in (
            Qt.Key.Key_1,
            Qt.Key.Key_2,
            Qt.Key.Key_3,
            Qt.Key.Key_4,
            Qt.Key.Key_5,
        ):
            level = {
                Qt.Key.Key_1: 1,
                Qt.Key.Key_2: 2,
                Qt.Key.Key_3: 3,
                Qt.Key.Key_4: 4,
                Qt.Key.Key_5: 5,
            }[key]
            self.format_line(f"h{level}")
            return

        super().keyPressEvent(event)

    def format_line(self, kind: str) -> None:
        """Форматирует текущий блок (строку/абзац Qt)."""
        cursor = self.textCursor()
        block = cursor.block()
        if not block.isValid():
            return

        text = block.text()
        start = block.position()

        # --- заголовки ---
        if kind.startswith("h") and kind[1:].isdigit():
            level = int(kind[1])
            level = max(1, min(6, level))
            # убрать старые # в начале
            body = re.sub(r"^#{1,6}\s*", "", text)
            new_text = (
                f"{'#' * level} {body.lstrip()}" if body.strip() else f"{'#' * level} "
            )
            cursor.beginEditBlock()
            cursor.setPosition(start)
            cursor.movePosition(
                QTextCursor.MoveOperation.EndOfBlock,
                QTextCursor.MoveMode.KeepAnchor,
            )
            cursor.insertText(new_text)
            cursor.endEditBlock()
            return

        # --- bold / italic / bold_italic ---
        markers = {
            "bold_italic": "***",
            "bold": "**",
            "italic": "*",
        }
        if kind not in markers:
            return
        m = markers[kind]

        # снять уже существующую обёртку *, **, *** с краёв
        core = text
        core = re.sub(r"^(\*{1,3})", "", core)
        core = re.sub(r"(\*{1,3})$", "", core)
        # если повторно нажали тот же стиль — toggle: оставить без маркеров
        stripped = text.strip()
        if (
            stripped.startswith(m)
            and stripped.endswith(m)
            and len(stripped) >= 2 * len(m)
        ):
            new_text = core
        else:
            new_text = f"{m}{core}{m}"

        cursor.beginEditBlock()
        cursor.setPosition(start)
        cursor.movePosition(
            QTextCursor.MoveOperation.EndOfBlock,
            QTextCursor.MoveMode.KeepAnchor,
        )
        cursor.insertText(new_text)
        cursor.endEditBlock()

    def highlight_line_at(self, pos: int, color: QColor) -> None:
        """Подсветка одной конкретной строки (на всю ширину), без текстового selection."""
        block = self.document().findBlock(pos)
        if not block.isValid():
            self.setExtraSelections([])
            return
        sel = QTextEdit.ExtraSelection()
        sel.format.setBackground(color)
        sel.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        # курсор на блок, без выделения символов
        c = QTextCursor(block)
        c.clearSelection()
        sel.cursor = c
        self.setExtraSelections([sel])
        # перерисовать viewport — иначе FullWidthSelection иногда не виден
        self.viewport().update()

    def clear_line_highlight(self) -> None:
        self.setExtraSelections([])
        self.viewport().update()

    def highlight_search_matches(self, ranges, current=None, select_all=False):
        """Подсветка вхождений поиска.

        ranges — список (start, end);
        current — текущее совпадение;
        select_all — рисовать все совпадения жёлтым.
        """
        if not select_all:
            self.setExtraSelections([])
            return

        all_fmt = QTextCharFormat()
        all_fmt.setBackground(self._search_all_color)

        cur_fmt = QTextCharFormat()
        cur_fmt.setBackground(self._search_current_bg)
        cur_fmt.setForeground(self._search_current_fg)

        cur_span = (current[0], current[1]) if current is not None else None

        extras = []
        for start, end in ranges:
            if start >= end:
                continue
            sel = QTextEdit.ExtraSelection()
            sel.format = cur_fmt if cur_span == (start, end) else all_fmt
            cursor = self.textCursor()
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            sel.cursor = cursor
            extras.append(sel)

        self.setExtraSelections(extras)

    def clear_search_highlight(self) -> None:
        self.setExtraSelections([])

    def get_line_info(self, pos: int) -> dict | None:
        """Каждая строка (блок) = отдельный абзац. Пустая строка тоже абзац."""
        block = self.document().findBlock(pos)
        if not block.isValid():
            return None

        line_no = block.blockNumber()
        is_empty = not block.text().strip()

        return {
            "line_no": line_no,
            "is_empty": is_empty,
            "para_idx": line_no,  # индекс абзаца = номер строки
            "offset": 0,
            "para_start_line": line_no,
            "para_end_line": line_no + 1,  # ровно одна строка
            "position": block.position(),
        }

    def get_paragraph_range(self, para_idx: int) -> tuple[int, int] | None:
        """(start_line, end_line exclusive) — ровно одна строка."""
        if para_idx < 0 or para_idx >= self.blockCount():
            return None
        return (para_idx, para_idx + 1)

    def get_paragraph_position(self, idx: int):
        """Позиция начала абзаца idx (для совместимости)."""
        r = self.get_paragraph_range(idx)
        if r is None:
            return None
        block = self.document().findBlockByNumber(r[0])
        return block.position() if block.isValid() else None

    def get_paragraph_index(self, pos: int) -> int:
        block = self.document().findBlock(pos)
        if not block.isValid():
            return -1
        return block.blockNumber()


class FindReplaceDialog(QDialog):
    """Поиск и замена: regex, учёт регистра, сторона (лево/право/оба)."""

    HISTORY_LIMIT = 20
    _HISTORY_KEY_FIND = "find_replace/history_find"
    _HISTORY_KEY_REPL = "find_replace/history_replace"

    def __init__(self, parent: "ParallelEditor"):
        super().__init__(parent)
        self.main = parent
        self.setMinimumWidth(480)
        self._last_editor = None
        self._active_editor = None  # панель, с которой открыли диалог
        self._replace_mode = True

        layout = QVBoxLayout(self)

        form = QFormLayout()
        self.find_edit = self._setup_combo("Что искать…")
        self.find_edit.lineEdit().returnPressed.connect(self.find_next)
        self.find_edit.lineEdit().setPlaceholderText("Что искать…")
        form.addRow("Найти:", self.find_edit)

        self.replace_label = QLabel("Заменить на:")
        self.replace_edit = self._setup_combo("На что заменить…")
        self.replace_edit.lineEdit().returnPressed.connect(self.replace_one)
        self.replace_edit.lineEdit().setPlaceholderText("На что заменить…")
        form.addRow(self.replace_label, self.replace_edit)
        layout.addLayout(form)

        opts = QHBoxLayout()
        self.case_cb = QCheckBox("Учитывать регистр")
        self.case_cb.setToolTip("Если включено — Hello и hello считаются разными")
        self.regex_cb = QCheckBox("Регулярное выражение")
        self.regex_cb.setToolTip(
            "Синтаксис Python re; в замене доступны \\1, \\g<name>"
        )
        self.select_all_cb = QCheckBox("Выделить все")
        self.select_all_cb.setToolTip(
            "Выделять все найденные совпадения цветом системного выделения"
        )
        opts.addWidget(self.case_cb)
        opts.addWidget(self.regex_cb)
        opts.addWidget(self.select_all_cb)
        opts.addStretch()
        layout.addLayout(opts)

        side_row = QHBoxLayout()
        side_row.addWidget(QLabel("Где:"))
        self.scope = QComboBox()
        self.scope.addItem("Активная панель", "focus")
        self.scope.addItem("Оригинал (слева)", "en")
        self.scope.addItem("Перевод (справа)", "ru")
        self.scope.addItem("Обе панели", "both")
        side_row.addWidget(self.scope, 1)
        layout.addLayout(side_row)

        btns = QHBoxLayout()
        self.btn_prev = QPushButton("Найти ранее")
        self.btn_prev.clicked.connect(self.find_prev)
        self.btn_next = QPushButton("Найти далее")
        self.btn_next.setDefault(True)
        self.btn_next.clicked.connect(self.find_next)
        self.btn_repl = QPushButton("Заменить")
        self.btn_repl.clicked.connect(self.replace_one)
        self.btn_all = QPushButton("Заменить все")
        self.btn_all.clicked.connect(self.replace_all)
        btns.addWidget(self.btn_prev)
        btns.addWidget(self.btn_next)
        btns.addWidget(self.btn_repl)
        btns.addWidget(self.btn_all)
        layout.addLayout(btns)

        self.status = QLabel("")
        self.status.setStyleSheet("color: #555;")
        layout.addWidget(self.status)

        close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close_box.rejected.connect(self.reject)
        layout.addWidget(close_box)

        self.find_edit.setFocus()
        self._load_history()
        self.find_edit.setFocus()

    def _on_select_all_toggled(self, checked: bool) -> None:
        """Перерисовать подсветку при переключении чекбокса."""
        pat = self._pattern()
        if pat is None:
            # нет валидного паттерна — просто снять подсветку
            for ed in (self.main.left_editor, self.main.right_editor):
                ed.clear_search_highlight()
            return
        # текущий span — тот, что сейчас выделен курсором (если есть)
        cur_editor, cur_span = self._current_cursor_span()
        self._highlight_all_in_editors(
            pat, current_editor=cur_editor, current_span=cur_span
        )

    def _current_cursor_span(self):
        """Вернуть (editor, (start, end)) активного редактора, если в нём есть выделение."""
        for ed in (self.main.left_editor, self.main.right_editor):
            cur = ed.textCursor()
            if cur.hasSelection():
                return ed, (cur.selectionStart(), cur.selectionEnd())
        return None, None

    def _setup_combo(self, placeholder: str) -> QComboBox:
        cb = QComboBox()
        cb.setEditable(True)
        cb.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        cb.setMaxVisibleItems(12)
        cb.lineEdit().setPlaceholderText(placeholder)
        cb.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        cb.setMinimumContentsLength(24)
        # контекстное меню: очистить историю
        cb.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        cb.customContextMenuRequested.connect(
            lambda pos, c=cb: self._history_context_menu(c, pos)
        )
        return cb

    def _history_context_menu(self, combo: QComboBox, pos) -> None:
        menu = QMenu(self)
        act_clear = menu.addAction("Очистить историю")
        act_clear.setEnabled(combo.count() > 0)
        chosen = menu.exec(combo.mapToGlobal(pos))
        if chosen is act_clear:
            combo.clear()
            self._save_history()

    def _combo_text(self, combo: QComboBox) -> str:
        return combo.currentText()

    def _remember(self, combo: QComboBox, value: str) -> None:
        """Добавить value в начало истории combo (без дублей)."""
        if not value:
            return
        # убрать существующее вхождение
        for i in range(combo.count() - 1, -1, -1):
            if combo.itemText(i) == value:
                combo.removeItem(i)
        combo.insertItem(0, value)
        # ограничить длину
        while combo.count() > self.HISTORY_LIMIT:
            combo.removeItem(combo.count() - 1)
        combo.setCurrentIndex(0)
        self._save_history()

    def _load_history(self) -> None:
        s = QSettings()
        for combo, key in (
            (self.find_edit, self._HISTORY_KEY_FIND),
            (self.replace_edit, self._HISTORY_KEY_REPL),
        ):
            items = s.value(key, [], type=list) or []
            combo.blockSignals(True)
            combo.clear()
            for it in items[: self.HISTORY_LIMIT]:
                combo.addItem(str(it))
            combo.setCurrentIndex(-1)
            combo.setEditText("")
            combo.blockSignals(False)

    def _save_history(self) -> None:
        s = QSettings()
        s.setValue(
            self._HISTORY_KEY_FIND,
            [self.find_edit.itemText(i) for i in range(self.find_edit.count())],
        )
        s.setValue(
            self._HISTORY_KEY_REPL,
            [self.replace_edit.itemText(i) for i in range(self.replace_edit.count())],
        )

    def set_replace_mode(self, enabled: bool) -> None:
        """True — полный диалог замены; False — только поиск."""
        self._replace_mode = enabled
        self.setWindowTitle("Заменить" if enabled else "Найти")
        self.replace_label.setVisible(enabled)
        self.replace_edit.setVisible(enabled)
        self.btn_repl.setVisible(enabled)
        self.btn_all.setVisible(enabled)
        # подогнать размер окна под видимые виджеты
        self.adjustSize()

    def _pattern(self):
        raw = self._combo_text(self.find_edit)
        if not raw:
            self.status.setText("Введите строку поиска")
            self.status.setStyleSheet("color: #c5221f;")
            return None

        # Учитывать регистр: флажок ВКЛ → case-sensitive (flags=0)
        # флажок ВЫКЛ → игнорировать регистр (re.IGNORECASE)
        flags = 0
        if not self.case_cb.isChecked():
            flags |= re.IGNORECASE

        try:
            if self.regex_cb.isChecked():
                return re.compile(raw, flags)
            return re.compile(re.escape(raw), flags)
        except re.error as e:
            self.status.setText(f"Ошибка regex: {e}")
            self.status.setStyleSheet("color: #c5221f;")
            return None

    def _editors(self):
        mode = self.scope.currentData()
        if mode == "en":
            return [self.main.left_editor]
        if mode == "ru":
            return [self.main.right_editor]
        if mode == "both":
            return [self.main.left_editor, self.main.right_editor]
        # focus: панель, с которой открыли диалог (диалог сам в фокусе)
        if self._active_editor is not None:
            return [self._active_editor]
        w = self.main.focusWidget()
        if w is self.main.right_editor:
            return [self.main.right_editor]
        return [self.main.left_editor]

    def _select_match(self, editor: "CodeEditor", start: int, end: int) -> None:
        cursor = editor.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        editor.centerCursor()
        editor.setFocus()
        editor.paragraph_clicked.emit(editor.editor_idx, start, True)
        editor.paragraph_clicked.emit(editor.editor_idx, start, True)

    def _highlight_all_in_editors(
        self, pat, current_editor=None, current_span=None
    ) -> None:
        """Подсветить все совпадения во всех целевых редакторах."""
        if pat is None:
            return
        select_all = self.select_all_cb.isChecked()
        for editor in self._editors():
            text = editor.toPlainText()
            ranges = [(m.start(), m.end()) for m in pat.finditer(text)]
            cur = current_span if editor is current_editor else None
            # пробрасываем флаг в редактор — он сам решит, каким цветом рисовать
            editor.highlight_search_matches(ranges, current=cur, select_all=select_all)

    def _clear_all_search_highlights(self) -> None:
        for ed in (self.main.left_editor, self.main.right_editor):
            ed.clear_search_highlight()

    def reject(self) -> None:
        self._clear_all_search_highlights()
        super().reject()

    def closeEvent(self, event) -> None:
        self._clear_all_search_highlights()
        super().closeEvent(event)

    def find_next(self) -> None:
        self._find(forward=True)

    def find_prev(self) -> None:
        self._find(forward=False)

    def _find(self, forward: bool = True) -> None:
        pat = self._pattern()
        if pat is None:
            return

        editors = self._editors()
        for editor in editors:
            text = editor.toPlainText()
            cursor = editor.textCursor()
            if forward:
                start_at = (
                    cursor.selectionEnd()
                    if cursor.hasSelection()
                    else cursor.position()
                )
                if self._last_editor is not editor and len(editors) > 1:
                    start_at = 0
                m = pat.search(text, start_at)
                if m is None and start_at > 0:
                    m = pat.search(text, 0)
            else:
                start_at = (
                    cursor.selectionStart()
                    if cursor.hasSelection()
                    else cursor.position()
                )
                matches = list(pat.finditer(text))
                m = None
                for cand in reversed(matches):
                    if cand.start() < start_at:
                        m = cand
                        break
                if m is None and matches:
                    m = matches[-1]  # wrap

            if m is not None:
                self._remember(self.find_edit, self._combo_text(self.find_edit))
                self._select_match(editor, m.start(), m.end())
                self._last_editor = editor
                self._highlight_all_in_editors(
                    pat, current_editor=editor, current_span=(m.start(), m.end())
                )
                total = sum(
                    len(list(pat.finditer(ed.toPlainText()))) for ed in self._editors()
                )
                case_info = (
                    "с учётом регистра"
                    if self.case_cb.isChecked()
                    else "без учёта регистра"
                )
                self.status.setText(
                    f"Найдено «{m.group()}» — совпадение, всего: {total} ({case_info})"
                )
                self.status.setStyleSheet("color: #188038;")
                return

        # ничего не найдено — всё равно обновить подсветку (пусто)
        self._highlight_all_in_editors(pat)
        self.status.setText("Ничего не найдено")
        self.status.setStyleSheet("color: #c5221f;")

    def replace_one(self) -> None:
        if not self._replace_mode:
            self.find_next()
            return
        pat = self._pattern()
        if pat is None:
            return
        repl = self.replace_edit.currentText()
        for editor in self._editors():
            cursor = editor.textCursor()
            if not cursor.hasSelection():
                continue
            selected = cursor.selectedText().replace(chr(0x2029), chr(10))
            m = pat.fullmatch(selected)
            if m is None:
                continue
            try:
                if self.regex_cb.isChecked():
                    new = pat.sub(repl, selected, count=1)
                else:
                    new = repl
            except re.error as e:
                self.status.setText(f"Ошибка замены: {e}")
                self.status.setStyleSheet("color: #c5221f;")
                return
            cursor.insertText(new)
            self._remember(self.find_edit, self._combo_text(self.find_edit))
            self.status.setText("Заменено 1")
            self.status.setStyleSheet("color: #188038;")
            self.find_next()
            return
        self.find_next()

    def replace_all(self) -> None:
        if not self._replace_mode:
            return
        pat = self._pattern()
        if pat is None:
            return
        repl = self.replace_edit.currentText()
        total = 0

        for editor in self._editors():
            text = editor.toPlainText()

            # Найти все совпадения
            matches = list(pat.finditer(text))
            if not matches:
                continue

            try:
                # Проверяем regex-замену на первом совпадении, чтобы поймать ошибку заранее
                if self.regex_cb.isChecked():
                    pat.sub(repl, matches[0].group(), count=1)
            except re.error as e:
                self.status.setText(f"Ошибка замены: {e}")
                self.status.setStyleSheet("color: #c5221f;")
                return

            # Сохранить позицию курсора (блок + столбец + высота на экране)
            cursor_state = editor.capture_cursor_state()

            # Все замены — одна операция для undo
            cursor = editor.textCursor()
            cursor.beginEditBlock()

            # Заменяем в ОБРАТНОМ порядке, чтобы позиции предыдущих совпадений не сдвигались
            for m in reversed(matches):
                cursor.setPosition(m.start())
                cursor.setPosition(m.end(), QTextCursor.MoveMode.KeepAnchor)
                try:
                    if self.regex_cb.isChecked():
                        new_text = pat.sub(repl, m.group(), count=1)
                    else:
                        new_text = repl
                    cursor.insertText(new_text)
                except re.error:
                    # Не должно произойти, но на всякий случай
                    continue

            cursor.endEditBlock()

            # Восстановить позицию курсора по содержимому блока
            editor.restore_cursor_state(cursor_state)

            total += len(matches)

        if total:
            self._remember(self.find_edit, self._combo_text(self.find_edit))
            self.status.setText(f"Заменено: {total} (Ctrl+Z для отмены)")
            self.status.setStyleSheet("color: #188038;")
            # Обновить подсветку
            pat2 = self._pattern()
            if pat2 is not None:
                self._highlight_all_in_editors(pat2)
        else:
            self.status.setText("Нечего заменять")
            self.status.setStyleSheet("color: #c5221f;")


DEFAULT_BNF = {
    "title": "",
    "orig_name": "",
    "author": "",
    "lang": "en-ru",
    "tags": [],
    "favorite": False,
    "description": "",
}

TAG_HISTORY_PATH = Path.home() / ".bnf_tag_history.json"


def _load_tag_history() -> list[str]:
    """Загрузить историю тегов из ~/.bnf_tag_history.json."""
    try:
        if TAG_HISTORY_PATH.exists():
            data = json.loads(TAG_HISTORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(t).strip() for t in data if str(t).strip()]
    except Exception:
        pass
    return []


def _save_tag_history(tags: list[str]) -> None:
    """Сохранить уникальные теги в историю (сортировка по алфавиту)."""
    existing = set(_load_tag_history())
    for t in tags:
        t = str(t).strip()
        if t:
            existing.add(t)
    try:
        TAG_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        sorted_tags = sorted(existing, key=lambda s: s.casefold())
        TAG_HISTORY_PATH.write_text(
            json.dumps(sorted_tags, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except Exception:
        pass


def _parse_filename_title_author(base_name: str) -> tuple[str, str]:
    """Из имени файла вида «Название [Автор]» извлечь title и author.

    base_name — stem без .en.md / .ru.md / .bnf.
    """
    name = base_name.strip()
    for suf in (".en.md", ".ru.md", ".md", ".bnf"):
        if name.lower().endswith(suf):
            name = name[: -len(suf)]
    m = re.match(r"^(.+?)\s*\[([^\]]+)\]\s*$", name)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return name, ""


class FlowLayout(QLayout):
    """Layout, который размещает виджеты в несколько строк с переносом."""

    def __init__(self, parent=None, margin=0, spacing=-1):
        super().__init__(parent)
        self._items = []
        self._spacing = spacing
        if margin >= 0:
            self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def spacing(self):
        if self._spacing >= 0:
            return self._spacing
        return (
            self.parentWidget()
            and self.parentWidget()
            .style()
            .pixelMetric(self.parentWidget().style().PM_LayoutHorizontalSpacing)
            or 6
        )

    def _do_layout(self, rect, test_only):
        m = self.contentsMargins()
        effective_rect = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x = effective_rect.x()
        y = effective_rect.y()
        line_height = 0
        spacing = self.spacing()

        for item in self._items:
            item_size = item.sizeHint()

            next_x = x + item_size.width() + spacing
            if next_x - spacing > effective_rect.right() and line_height > 0:
                x = effective_rect.x()
                y = y + line_height + spacing
                next_x = x + item_size.width() + spacing
                line_height = 0

            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), item_size))

            x = next_x
            line_height = max(line_height, item_size.height())

        return y + line_height - rect.y() + m.bottom()


class TagChip(QWidget):
    """Виджет-тег в виде 'пилюли'. Кликабельный, меняет цвет."""

    clicked = Signal(str, bool)  # tag_name, is_selected

    def __init__(self, text: str, selected: bool = False, parent=None):
        super().__init__(parent)
        self.text = text
        self.selected = selected
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)
        self._hover = False
        self._update_style()

    def _update_style(self):
        """Обновить стиль и перерисовать."""
        self.update()  # вызвать перерисовку

    def paintEvent(self, event):
        """Отрисовка чипа."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if self.selected:
            if self._hover:
                bg = QColor("#1557b0")
            else:
                bg = QColor("#1a73e8")
            fg = QColor("white")
        else:
            if self._hover:
                bg = QColor("#d0d0d0")
            else:
                bg = QColor("#e0e0e0")
            fg = QColor("#333")

        # рисуем скруглённый прямоугольник
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg)
        painter.drawRoundedRect(self.rect(), 12, 12)

        # рисуем текст
        painter.setPen(fg)
        font = QFont("Segoe UI", 10)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.text)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected = not self.selected
            self._update_style()
            self.clicked.emit(self.text, self.selected)
        super().mousePressEvent(event)

    def enterEvent(self, event):
        self._hover = True
        self._update_style()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        self._update_style()
        super().leaveEvent(event)

    def sizeHint(self):
        font_metrics = self.fontMetrics()
        text_width = font_metrics.horizontalAdvance(self.text)
        return QSize(text_width + 24, 28)


class MetadataDialog(QDialog):
    """Редактор метаданных книги (.bnf).

    schema:
      title, orig_name, author, lang (статично «en-ru»),
      tags (list), favorite (bool), description
    """

    def __init__(
        self,
        parent,
        data: dict | None = None,
        path: str = "",
        file_base_name: str = "",
    ):
        super().__init__(parent)
        self.setWindowTitle("Метаданные книги (.bnf)")
        self.setMinimumWidth(1100)
        self.setMinimumHeight(820)

        data = {**DEFAULT_BNF, **(data or {})}
        tags_raw = data.get("tags") or []
        if isinstance(tags_raw, str):
            current_tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
        elif isinstance(tags_raw, list):
            current_tags = [str(t).strip() for t in tags_raw if str(t).strip()]
        else:
            current_tags = []

        # предзаполнение title/author из имени файла, если поля пусты
        title = str(data.get("title") or "").strip()
        author = str(data.get("author") or "").strip()
        if file_base_name and (not title or not author):
            parsed_title, parsed_author = _parse_filename_title_author(file_base_name)
            if not title and parsed_title:
                title = parsed_title
            if not author and parsed_author:
                author = parsed_author

        layout = QVBoxLayout(self)
        if path:
            layout.addWidget(QLabel(f"Файл: {path}"))

        form = QFormLayout()

        self.title_edit = QLineEdit(title)
        form.addRow("Название:", self.title_edit)

        self.orig_name_edit = QLineEdit(str(data.get("orig_name") or ""))
        form.addRow("Оригинальное название:", self.orig_name_edit)

        self.author_edit = QLineEdit(author)
        form.addRow("Автор:", self.author_edit)

        # lang — статично en-ru
        self.lang_edit = QLineEdit("en-ru")
        self.lang_edit.setReadOnly(True)
        self.lang_edit.setStyleSheet("background: #f0f0f0; color: #555;")
        self.lang_edit.setToolTip("Пока фиксированное значение en-ru")
        form.addRow("Язык:", self.lang_edit)

        self.favorite_cb = QCheckBox()
        fav = data.get("favorite")
        if isinstance(fav, str):
            fav = fav.lower() in ("1", "true", "yes", "да")
        self.favorite_cb.setChecked(bool(fav))
        form.addRow("Избранное", self.favorite_cb)

        # --- теги: история + чекбоксы + добавление ---
        tags_box = QGroupBox("Теги")
        tags_layout = QVBoxLayout(tags_box)

        self.tags_container = QWidget()
        self.tags_flow = FlowLayout(self.tags_container, margin=4, spacing=4)
        self.tags_container.setLayout(self.tags_flow)
        self.tags_container.setMinimumHeight(80)
        self.tags_container.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        tags_layout.addWidget(self.tags_container)

        self._tag_chips: dict[str, TagChip] = {}

        history = _load_tag_history()
        all_known = sorted(
            set(history) | set(current_tags),
            key=lambda s: s.casefold(),
        )

        for tag in all_known:
            self._add_tag_chip(tag, tag in current_tags)

        add_row = QHBoxLayout()
        self.new_tag_edit = QLineEdit()
        self.new_tag_edit.setPlaceholderText("Новый тег…")
        self.new_tag_edit.returnPressed.connect(self._add_new_tag)
        btn_add_tag = QPushButton("Добавить")
        btn_add_tag.clicked.connect(self._add_new_tag)
        add_row.addWidget(self.new_tag_edit, 1)
        add_row.addWidget(btn_add_tag)
        tags_layout.addLayout(add_row)

        form.addRow(tags_box)

        self.description_edit = QTextEdit()
        self.description_edit.setPlainText(str(data.get("description") or ""))
        self.description_edit.setMaximumHeight(120)
        form.addRow("Описание:", self.description_edit)

        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def keyPressEvent(self, event):
        """Обработка Ctrl+S для сохранения."""
        if (
            event.modifiers() == Qt.KeyboardModifier.ControlModifier
            and event.key() == Qt.Key.Key_S
        ):
            self.accept()  # эквивалентно нажатию кнопки Save
            return
        super().keyPressEvent(event)

    def _add_tag_chip(self, tag: str, selected: bool) -> None:
        """Добавить чип тега в FlowLayout."""
        if tag in self._tag_chips:
            # уже есть — просто обновить состояние
            chip = self._tag_chips[tag]
            if chip.selected != selected:
                chip.selected = selected
                chip._update_style()
            return

        chip = TagChip(tag, selected)
        chip.clicked.connect(self._on_tag_clicked)
        self._tag_chips[tag] = chip
        self.tags_flow.addWidget(chip)

    def _on_tag_clicked(self, tag: str, selected: bool) -> None:
        """Обработчик клика по чипу."""
        pass  # состояние уже обновлено в TagChip

    def _add_new_tag(self) -> None:
        text = self.new_tag_edit.text().strip()
        if not text:
            return
        self._add_tag_chip(text, True)
        self.new_tag_edit.clear()

    def result_data(self) -> dict:
        selected_tags = [tag for tag, chip in self._tag_chips.items() if chip.selected]
        all_tags = list(self._tag_chips.keys())
        _save_tag_history(all_tags)

        return {
            "title": self.title_edit.text().strip(),
            "orig_name": self.orig_name_edit.text().strip(),
            "author": self.author_edit.text().strip(),
            "lang": "en-ru",
            "tags": selected_tags,
            "favorite": self.favorite_cb.isChecked(),
            "description": self.description_edit.toPlainText().strip(),
        }


class ParallelEditor(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Parallel Markdown Editor")
        self.resize(1400, 800)
        self._current_theme = "light"

        self._en_path = None
        self._ru_path = None
        self.current_file_base = None
        self._restoring_positions = False

        # Debounce для сохранения позиций курсора/скролла
        self._positions_timer = QTimer()
        self._positions_timer.setSingleShot(True)
        self._positions_timer.setInterval(500)
        self._positions_timer.timeout.connect(self._save_current_positions)

        # Отслеживание изменений файлов на диске другими программами.
        self._disk_fingerprints: dict[str, str | None] = {"en": None, "ru": None}
        self._file_watcher = QFileSystemWatcher(self)
        self._file_watcher.fileChanged.connect(self._on_watched_path_changed)
        self._file_watcher.directoryChanged.connect(self._on_watched_path_changed)
        self._file_check_timer = QTimer(self)
        self._file_check_timer.setSingleShot(True)
        self._file_check_timer.setInterval(300)
        self._file_check_timer.timeout.connect(self._check_external_changes)

        # Debounce для оглавлений
        self._outline_timer_en = QTimer()
        self._outline_timer_en.setSingleShot(True)
        self._outline_timer_en.setInterval(500)
        self._outline_timer_en.timeout.connect(self._rebuild_left_outline)

        self._outline_timer_ru = QTimer()
        self._outline_timer_ru.setSingleShot(True)
        self._outline_timer_ru.setInterval(500)
        self._outline_timer_ru.timeout.connect(self._rebuild_right_outline)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(2)

        headers = QHBoxLayout()
        self.lbl_en = QLabel("Оригинал (.en.md)")
        self.lbl_en.setStyleSheet("font-weight: bold; color: #1a73e8;")
        self.lbl_ru = QLabel("Перевод (.ru.md)")
        self.lbl_ru.setStyleSheet("font-weight: bold; color: #188038;")
        headers.addWidget(self.lbl_en, 1)
        headers.addWidget(self.lbl_ru, 1)
        root.addLayout(headers)

        editors_row = QHBoxLayout()
        editors_row.setSpacing(2)

        self.left_outline = HeadingOutline("left")
        self.left_collapsible = CollapsibleWidget(
            "Оглавление",
            settings_key="left_outline",
            orientation="vertical",
        )
        self.left_collapsible.add_widget(self.left_outline)
        # Фиксируем ширину контейнера — как у самого Outline
        self.left_collapsible.setMinimumWidth(0)
        self.left_collapsible.setMaximumWidth(202)

        self.left_editor = CodeEditor(0)
        self.right_editor = CodeEditor(1)
        self.right_outline = HeadingOutline("right")
        self.right_collapsible = CollapsibleWidget(
            "Оглавление",
            settings_key="right_outline",
            orientation="vertical",
        )
        self.right_collapsible.add_widget(self.right_outline)
        self.right_collapsible.setMinimumWidth(0)
        self.right_collapsible.setMaximumWidth(202)

        editors_row.addWidget(self.left_collapsible, 0)
        editors_row.addWidget(self.left_editor, 1)
        editors_row.addWidget(self.right_editor, 1)
        editors_row.addWidget(self.right_collapsible, 0)
        root.addLayout(editors_row, 1)

        self.editors = [self.left_editor, self.right_editor]
        self.left_editor.paragraph_clicked.connect(self._sync_paragraph)
        self.right_editor.paragraph_clicked.connect(self._sync_paragraph)
        self.left_editor.textChanged.connect(lambda: self._on_text_changed("en"))
        self.right_editor.textChanged.connect(lambda: self._on_text_changed("ru"))
        # Состояние «не сохранено» берём у документа Qt, а не из своих флагов:
        # так оно согласовано с undo/redo и сбросом при загрузке/сохранении.
        self.left_editor.document().modificationChanged.connect(
            self._on_document_modified
        )
        self.right_editor.document().modificationChanged.connect(
            self._on_document_modified
        )
        self.left_editor.cursorPositionChanged.connect(
            lambda: self._update_active_heading(self.left_editor, self.left_outline)
        )
        self.right_editor.cursorPositionChanged.connect(
            lambda: self._update_active_heading(self.right_editor, self.right_outline)
        )
        self.left_outline.heading_activated.connect(
            lambda pos: self._goto_heading(self.left_editor, pos)
        )
        self.right_outline.heading_activated.connect(
            lambda pos: self._goto_heading(self.right_editor, pos)
        )

        self.setStatusBar(QStatusBar())
        self._create_menu()

        # --- Статистика в статус-баре ---
        self._stats_timer = QTimer()
        self._stats_timer.setSingleShot(True)
        self._stats_timer.setInterval(1000)
        self._stats_timer.timeout.connect(self._update_stats)

        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("padding: 0 8px;")
        self.statusBar().addPermanentWidget(self.stats_label)

        self.cursor_label = QLabel("")
        self.cursor_label.setStyleSheet("padding: 0 8px;")
        self.statusBar().addPermanentWidget(self.cursor_label)

        # Подключить к изменению текста и курсора
        self.left_editor.textChanged.connect(self._schedule_stats_update)
        self.right_editor.textChanged.connect(self._schedule_stats_update)
        self.left_editor.cursorPositionChanged.connect(self._schedule_stats_update)
        self.right_editor.cursorPositionChanged.connect(self._update_cursor_position)
        self.right_editor.cursorPositionChanged.connect(self._update_cursor_position)

        # Сохранять позицию курсора/скролла (с debounce)
        for editor in (self.left_editor, self.right_editor):
            editor.cursorPositionChanged.connect(self._schedule_positions_save)
            editor.verticalScrollBar().valueChanged.connect(
                self._schedule_positions_save
            )

        # Инициализация проверки структуры
        self.structure_checker = StructureChecker()
        self.structure_thread = StructureCheckThread(self.structure_checker)
        self.structure_thread.finished.connect(self._on_structure_check_finished)
        self.structure_thread.started.connect(self._on_structure_check_started)

        # Debounce таймер — не запускать проверку чаще, чем раз в 1000мс
        self._structure_check_timer = QTimer()
        self._structure_check_timer.setSingleShot(True)
        self._structure_check_timer.setInterval(1000)
        self._structure_check_timer.timeout.connect(self._run_structure_check)

        # Сворачиваемая панель проверки структуры
        self.structure_collapsible = CollapsibleWidget(
            "Проверка структуры",
            settings_key="structure_check",
            orientation="horizontal",
            parent=self,
        )

        # Панель результатов
        self.structure_panel = StructurePanel()
        self.structure_panel.setMaximumHeight(150)
        self.structure_panel.problem_activated.connect(self._on_structure_problem)
        self.structure_panel.filters_changed.connect(self._schedule_structure_check)

        # Индикатор загрузки
        self.structure_status = QLabel("✓ Структура проверена")
        self.structure_status.setStyleSheet("color: #188038; padding: 4px;")

        # Подключение к изменению текста
        self.left_editor.textChanged.connect(self._schedule_structure_check)
        self.right_editor.textChanged.connect(self._schedule_structure_check)

        structure_box = QGroupBox("Проверка структуры")
        structure_layout = QVBoxLayout(structure_box)
        structure_layout.addWidget(self.structure_panel)
        self.structure_collapsible.add_widget(structure_box)
        root.addWidget(self.structure_collapsible)

        # Применяем сохранённую тему
        saved_theme = QSettings().value("ui/theme", "light")
        self.apply_theme(saved_theme)

        # Применяем сохранённый размер текста
        self._apply_font_size(QSettings().value("ui/font_size", 11, type=int))

        self.statusBar().showMessage("Клик по строке — подсветка пары и выравнивание")

    @staticmethod
    def _count_words(text: str) -> int:
        """Подсчитать количество слов в тексте."""
        if not text.strip():
            return 0
        # Разделяем по пробелам и фильтрам пустые строки
        import re

        words = re.findall(r"\b\w+\b", text)
        return len(words)

    def _schedule_stats_update(self) -> None:
        """Запланировать обновление статистики с debounce."""
        self._stats_timer.start()

    def _update_stats(self) -> None:
        """Обновить статистику в статус-баре."""
        en_text = self.left_editor.toPlainText()
        ru_text = self.right_editor.toPlainText()

        en_words = self._count_words(en_text)
        ru_words = self._count_words(ru_text)
        en_chars = len(en_text)
        ru_chars = len(ru_text)

        # Подсчёт абзацев через парсер (если доступен)
        en_paras = 0
        ru_paras = 0
        ru_non_empty = 0
        completion = 0

        if hasattr(self, "structure_checker"):
            en_paras_list = self.structure_checker.parser.parse(en_text)
            ru_paras_list = self.structure_checker.parser.parse(ru_text)
            en_paras = sum(1 for p in en_paras_list if not p.is_empty)
            ru_paras = sum(1 for p in ru_paras_list if not p.is_empty)
            ru_non_empty = ru_paras
            if en_paras > 0:
                completion = int(ru_non_empty / en_paras * 100)
                completion = min(completion, 100)
        else:
            # Fallback: считаем непустые строки
            en_paras = sum(1 for line in en_text.split("\n") if line.strip())
            ru_paras = sum(1 for line in ru_text.split("\n") if line.strip())
            if en_paras > 0:
                completion = int(ru_paras / en_paras * 100)
                completion = min(completion, 100)

        # Форматирование
        stats = (
            f"Оригинал: {en_words:,} слов · {en_chars:,} зн. · {en_paras} абз.  |  "
            f"Перевод: {ru_words:,} слов · {ru_chars:,} зн. · {ru_paras} абз.  |  "
            f"Готово: {completion}%"
        )
        self.stats_label.setText(stats)

        # Обновить позицию курсора
        self._update_cursor_position()

    def _update_cursor_position(self) -> None:
        """Обновить позицию курсора в статус-баре."""
        # Берём позицию из активного редактора
        w = self.focusWidget()
        if w is self.right_editor:
            editor = self.right_editor
            side = "Перевод"
        else:
            editor = self.left_editor
            side = "Оригинал"

        cursor = editor.textCursor()
        line = cursor.blockNumber() + 1
        col = cursor.columnNumber() + 1
        self.cursor_label.setText(f"{side}: стр. {line}, стлб. {col}")

    def _on_structure_problem(self, problem: StructureProblem) -> None:
        """Перейти к проблемному абзацу."""
        if problem.en_pos is not None:
            cursor = self.left_editor.textCursor()
            cursor.setPosition(problem.en_pos)
            self.left_editor.setTextCursor(cursor)
            self.left_editor.centerCursor()
            self.left_editor.paragraph_clicked.emit(
                self.left_editor.editor_idx, problem.en_pos, True
            )
            self.left_editor.paragraph_clicked.emit(
                self.left_editor.editor_idx, problem.en_pos, True
            )

        if problem.ru_pos is not None:
            cursor = self.right_editor.textCursor()
            cursor.setPosition(problem.ru_pos)
            self.right_editor.setTextCursor(cursor)
            self.right_editor.centerCursor()
            self.right_editor.paragraph_clicked.emit(
                self.right_editor.editor_idx, problem.ru_pos, True
            )
            self.right_editor.paragraph_clicked.emit(
                self.right_editor.editor_idx, problem.ru_pos, True
            )

    def _schedule_structure_check(self) -> None:
        """Запланировать проверку структуры с debounce."""
        self._structure_check_timer.start()

    def _run_structure_check(self) -> None:
        """Запустить проверку структуры в фоне."""
        en_text = self.left_editor.toPlainText()
        ru_text = self.right_editor.toPlainText()
        filters = self.structure_panel.get_filters()
        self.structure_thread.check(en_text, ru_text, filters)

    def _on_structure_check_started(self) -> None:
        """Показать индикатор загрузки."""
        self.structure_status.setText("⏳ Проверка структуры...")
        self.structure_status.setStyleSheet("color: #1a73e8; padding: 4px;")

    def _on_structure_check_finished(self, problems: list) -> None:
        """Обновить панель результатов."""
        self.structure_panel.update_problems(problems)

        if not problems:
            # 🟢 Нет замечаний
            self.structure_collapsible.set_status("🟢 OK", "#188038")
            return

        has_critical = any(
            p.problem_type
            in (
                ProblemType.EMPTY_TRANSLATION,
                ProblemType.STRUCTURE_MISMATCH,
            )
            for p in problems
        )

        if has_critical:
            # 🔴 Пустые переводы или рассинхрон
            self.structure_collapsible.set_status(
                f"🔴 {len(problems)} проблем", "#c5221f"
            )
        else:
            # 🟡 Только расхождения по длине
            self.structure_collapsible.set_status(
                f"🟡 {len(problems)} проблем", "#f9ab00"
            )

    def apply_theme(self, theme: str) -> None:
        """Применяет светлую или тёмную тему ко всему приложению."""
        app = QApplication.instance()
        if theme == "dark":
            app.setStyle("Fusion")
            palette = QPalette()
            palette.setColor(QPalette.ColorRole.Window, QColor(53, 53, 53))
            palette.setColor(QPalette.ColorRole.WindowText, QColor(255, 255, 255))
            palette.setColor(QPalette.ColorRole.Base, QColor(35, 35, 35))
            palette.setColor(QPalette.ColorRole.AlternateBase, QColor(53, 53, 53))
            palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(25, 25, 25))
            palette.setColor(QPalette.ColorRole.ToolTipText, QColor(255, 255, 255))
            palette.setColor(QPalette.ColorRole.Text, QColor(255, 255, 255))
            palette.setColor(QPalette.ColorRole.Button, QColor(53, 53, 53))
            palette.setColor(QPalette.ColorRole.ButtonText, QColor(255, 255, 255))
            palette.setColor(QPalette.ColorRole.BrightText, QColor(255, 0, 0))
            palette.setColor(QPalette.ColorRole.Link, QColor(42, 130, 218))
            palette.setColor(QPalette.ColorRole.Highlight, QColor(42, 130, 218))
            palette.setColor(QPalette.ColorRole.HighlightedText, QColor(35, 35, 35))
            palette.setColor(
                QPalette.ColorGroup.Disabled,
                QPalette.ColorRole.Text,
                QColor(128, 128, 128),
            )
            palette.setColor(
                QPalette.ColorGroup.Disabled,
                QPalette.ColorRole.ButtonText,
                QColor(128, 128, 128),
            )
            palette.setColor(
                QPalette.ColorGroup.Disabled,
                QPalette.ColorRole.WindowText,
                QColor(128, 128, 128),
            )
            app.setPalette(palette)
            app.setStyleSheet(
                """
                    QToolTip { color: #ffffff; background-color: #2b2b2b; border: 1px solid #555555; padding: 4px; }
                    QMenuBar { background-color: #353535; color: #ffffff; }
                    QMenuBar::item:selected { background-color: #505050; }
                    QMenu { background-color: #353535; color: #ffffff; border: 1px solid #555555; }
                    QMenu::item:selected { background-color: #2a82da; }
                    QStatusBar { background-color: #252526; color: #cccccc; }
                    QScrollBar:vertical { background: #1e1e1e; width: 10px; margin: 0 }
                    QScrollBar::handle:vertical { background: #3c3c3c; min-height: 20px; border-radius: 5px; }
                    QScrollBar::handle:vertical:hover { background: #505050; }
                    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
                    QScrollBar:horizontal { background: #1e1e1e; height: 10px; margin: 0 }
                    QScrollBar::handle:horizontal { background: #3c3c3c; min-width: 20px; border-radius: 5px; }
                    QScrollBar::handle:horizontal:hover { background: #505050;}
                    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
                    """
            )
        else:
            app.setStyle("Fusion")
            # На macOS в тёмном системном режиме app.style().standardPalette()
            # возвращает тёмную палитру, поэтому светлую задаём явно.
            palette = QPalette()
            palette.setColor(QPalette.ColorRole.Window, QColor(239, 239, 239))
            palette.setColor(QPalette.ColorRole.WindowText, QColor(0, 0, 0))
            palette.setColor(QPalette.ColorRole.Base, QColor(255, 255, 255))
            palette.setColor(
                QPalette.ColorRole.AlternateBase, QColor(247, 247, 247)
            )
            palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(255, 255, 220))
            palette.setColor(QPalette.ColorRole.ToolTipText, QColor(0, 0, 0))
            palette.setColor(QPalette.ColorRole.Text, QColor(0, 0, 0))
            palette.setColor(QPalette.ColorRole.Button, QColor(239, 239, 239))
            palette.setColor(QPalette.ColorRole.ButtonText, QColor(0, 0, 0))
            palette.setColor(QPalette.ColorRole.Light, QColor(255, 255, 255))
            palette.setColor(QPalette.ColorRole.Midlight, QColor(201, 201, 201))
            palette.setColor(QPalette.ColorRole.Dark, QColor(159, 159, 159))
            palette.setColor(QPalette.ColorRole.Mid, QColor(183, 183, 183))
            palette.setColor(QPalette.ColorRole.Shadow, QColor(119, 119, 119))
            palette.setColor(QPalette.ColorRole.BrightText, QColor(255, 0, 0))
            palette.setColor(QPalette.ColorRole.Link, QColor(0, 0, 255))
            palette.setColor(QPalette.ColorRole.Highlight, QColor(48, 140, 198))
            palette.setColor(
                QPalette.ColorRole.HighlightedText, QColor(255, 255, 255)
            )
            palette.setColor(
                QPalette.ColorRole.PlaceholderText, QColor(128, 128, 128)
            )
            palette.setColor(
                QPalette.ColorGroup.Disabled,
                QPalette.ColorRole.Text,
                QColor(184, 184, 184),
            )
            palette.setColor(
                QPalette.ColorGroup.Disabled,
                QPalette.ColorRole.ButtonText,
                QColor(184, 184, 184),
            )
            palette.setColor(
                QPalette.ColorGroup.Disabled,
                QPalette.ColorRole.WindowText,
                QColor(184, 184, 184),
            )
            palette.setColor(
                QPalette.ColorGroup.Disabled,
                QPalette.ColorRole.Base,
                QColor(239, 239, 239),
            )
            app.setPalette(palette)
            app.setStyleSheet("""
                    QScrollBar:vertical { background: #f5f5f5; width: 10px; margin: 0 }
                    QScrollBar::handle:vertical { background: #c8c8c8; min-height: 20px; border-radius: 5px; }
                    QScrollBar::handle:vertical:hover { background: #b0b0b0; }
                    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
                    QScrollBar:horizontal { background: #f5f5f5; height: 10px; margin: 0 }
                    QScrollBar::handle:horizontal { background: #c8c8c8; min-width: 20px; border-radius: 5px; }
                    QScrollBar::handle:horizontal:hover { background: #b0b0b0; }
                    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
                """)

        # Обновляем кастомные виджеты
        self.left_collapsible.set_theme(theme)
        self.left_editor.set_theme(theme)
        self.left_outline.set_theme(theme)

        self.right_collapsible.set_theme(theme)
        self.right_editor.set_theme(theme)
        self.right_outline.set_theme(theme)

        self.structure_collapsible.set_theme(theme)
        self.structure_panel.set_theme(theme)

        # Сохраняем выбор
        QSettings().setValue("ui/theme", theme)
        self._current_theme = theme

        # Обновляем галочки в меню
        self._update_theme_menu()

    MAX_RECENT_FILES = 10
    _RECENT_FILES_KEY = "recent_files"

    MAX_POSITION_ENTRIES = 200
    _FILE_POSITIONS_KEY = "file_positions"

    def _load_file_positions(self) -> dict:
        """Загрузить сохранённые позиции курсора/скролла по путям файлов."""
        data = QSettings().value(self._FILE_POSITIONS_KEY, {}) or {}
        return dict(data) if isinstance(data, dict) else {}

    def _save_file_positions(self, positions: dict) -> None:
        """Сохранить словарь позиций в QSettings."""
        QSettings().setValue(self._FILE_POSITIONS_KEY, positions)

    def _editor_positions(self) -> dict:
        """Текущие позиции панелей: путь файла → {pos, scroll}."""
        result = {}
        for path, editor in (
            (self._en_path, self.left_editor),
            (self._ru_path, self.right_editor),
        ):
            if not path:
                continue
            try:
                if not Path(path).is_file():
                    continue
            except OSError:
                continue
            result[str(path)] = {
                "pos": editor.textCursor().position(),
                "scroll": editor.verticalScrollBar().value(),
                # Положение строки с курсором относительно верха viewport,
                # чтобы восстановить её на том же месте экрана.
                "y": editor.cursorRect(editor.textCursor()).top(),
            }
        return result

    def _schedule_positions_save(self, *_args) -> None:
        """Запланировать сохранение позиции (debounce)."""
        if self._restoring_positions:
            return
        self._positions_timer.start()

    def _save_current_positions(self) -> None:
        """Сохранить позиции открытых файлов."""
        if self._restoring_positions:
            return
        updates = self._editor_positions()
        if not updates:
            return

        positions = self._load_file_positions()
        # Переносим обновлённые пути в конец, чтобы при обрезке
        # удалялись самые старые записи.
        for path in updates:
            positions.pop(path, None)
        positions.update(updates)

        if len(positions) > self.MAX_POSITION_ENTRIES:
            for path in list(positions)[: len(positions) - self.MAX_POSITION_ENTRIES]:
                positions.pop(path, None)

        self._save_file_positions(positions)

    def _restore_current_positions(self) -> None:
        """Восстановить позиции курсора/скролла для открытых файлов."""
        positions = self._load_file_positions()
        self._restoring_positions = True
        self.left_editor._syncing = True
        self.right_editor._syncing = True
        try:
            for path, editor in (
                (self._en_path, self.left_editor),
                (self._ru_path, self.right_editor),
            ):
                if not path:
                    continue
                data = positions.get(str(path))
                if not isinstance(data, dict):
                    continue

                # Позиция могла выйти за пределы файла после изменений.
                text_len = len(editor.toPlainText())
                pos = int(data.get("pos", 0) or 0)
                pos = max(0, min(pos, text_len))
                cursor = editor.textCursor()
                cursor.setPosition(pos)
                editor.setTextCursor(cursor)

                scrollbar = editor.verticalScrollBar()
                if "y" in data:
                    # Восстановить строку с курсором на той же высоте экрана.
                    editor.scroll_cursor_to_y(cursor, int(data["y"] or 0))
                else:
                    # Старый формат: только значение скроллбара.
                    scroll = int(data.get("scroll", 0) or 0)
                    scrollbar.setValue(
                        max(scrollbar.minimum(), min(scroll, scrollbar.maximum()))
                    )
        finally:
            self.left_editor._syncing = False
            self.right_editor._syncing = False
            self._restoring_positions = False

    def _forget_file_positions(self, paths) -> None:
        """Удалить сохранённые позиции для указанных путей."""
        positions = self._load_file_positions()
        removed = False
        for path in paths:
            if path and str(path) in positions:
                positions.pop(str(path), None)
                removed = True
        if removed:
            self._save_file_positions(positions)

    def _load_recent_files(self) -> list[str]:
        """Загрузить список недавних файлов из QSettings."""
        s = QSettings()
        files = s.value(self._RECENT_FILES_KEY, [], type=list) or []
        return [str(f) for f in files]

    def _save_recent_files(self, files: list[str]) -> None:
        """Сохранить список недавних файлов в QSettings."""
        QSettings().setValue(self._RECENT_FILES_KEY, files)

    def _add_recent_file(self, path: str) -> None:
        """Добавить файл в начало списка недавних (без дубликатов, макс. MAX_RECENT_FILES)."""
        if not path:
            return
        files = self._load_recent_files()
        # Убираем существующее вхождение
        files = [f for f in files if f != path]
        # Вставляем в начало
        files.insert(0, path)
        # Ограничиваем длину
        files = files[: self.MAX_RECENT_FILES]
        self._save_recent_files(files)
        self._rebuild_recent_menu()

    def _rebuild_recent_menu(self) -> None:
        """Перестроить подменю «Недавние файлы»."""
        if not hasattr(self, "_recent_menu"):
            return

        self._recent_menu.clear()
        files = self._load_recent_files()

        if not files:
            empty_action = self._recent_menu.addAction("(пусто)")
            empty_action.setEnabled(False)
        else:
            for path in files:
                # Показываем только имя файла, полный путь — в tooltip
                name = Path(path).name
                action = self._recent_menu.addAction(name)
                action.setToolTip(path)
                action.triggered.connect(
                    lambda checked=False, p=path: self._open_recent_file(p)
                )

            self._recent_menu.addSeparator()
            clear_action = self._recent_menu.addAction("Очистить список")
            clear_action.triggered.connect(self._clear_recent_files)

    def _open_recent_file(self, file_path: str) -> None:
        """Открыть файл из списка недавних."""
        p = Path(file_path)
        if not p.exists():
            reply = QMessageBox.warning(
                self,
                "Файл не найден",
                f"Файл не существует:\n{file_path}\n\nУдалить его из списка недавних?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                files = self._load_recent_files()
                files = [f for f in files if f != file_path]
                self._save_recent_files(files)
                self._forget_file_positions([file_path])
                self._rebuild_recent_menu()
            return

        if not file_path:
            return

        self.open_path(file_path)

    def _clear_recent_files(self) -> None:
        """Очистить список недавних файлов."""
        self._save_recent_files([])
        self._save_file_positions({})
        self._rebuild_recent_menu()

    def _create_menu(self):
        menubar = self.menuBar()
        file_menu = menubar.addMenu("&Файл")

        open_action = QAction("Открыть пару…", self)
        open_action.setShortcut(QKeySequence.StandardKey.Open)
        open_action.triggered.connect(self._open_files)
        file_menu.addAction(open_action)

        save_action = QAction("Сохранить", self)
        save_action.setShortcut(QKeySequence.StandardKey.Save)
        save_action.triggered.connect(self._save_files)
        file_menu.addAction(save_action)

        save_as_action = QAction("Сохранить как…", self)
        save_as_action.setShortcut(QKeySequence.StandardKey.SaveAs)
        save_as_action.triggered.connect(self._save_files_as)
        file_menu.addAction(save_as_action)

        file_menu.addSeparator()
        meta_action = QAction("Метаданные книги (.bnf)…", self)
        meta_action.setShortcut(QKeySequence("Ctrl+M"))
        meta_action.triggered.connect(self._edit_metadata)
        file_menu.addAction(meta_action)

        # --- Недавние файлы ---
        self._recent_menu = file_menu.addMenu("Недавние файлы")
        self._rebuild_recent_menu()

        file_menu.addSeparator()
        export_pdf_action = QAction("Экспорт в PDF…", self)
        export_pdf_action.triggered.connect(lambda: self._export("pdf"))
        file_menu.addAction(export_pdf_action)

        export_epub_action = QAction("Экспорт в EPUB…", self)
        export_epub_action.triggered.connect(lambda: self._export("epub"))
        file_menu.addAction(export_epub_action)

        file_menu.addSeparator()
        quit_action = QAction("Выход", self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        edit_menu = menubar.addMenu("&Правка")
        find_action = QAction("Найти…", self)
        find_action.setShortcut(QKeySequence.StandardKey.Find)
        find_action.triggered.connect(self._show_find)
        edit_menu.addAction(find_action)

        replace_action = QAction("Заменить…", self)
        replace_action.setShortcut(QKeySequence("Ctrl+R"))
        replace_action.triggered.connect(self._show_find_replace)
        edit_menu.addAction(replace_action)

        edit_menu.addSeparator()
        correct_action = QAction("Исправить текст (обе панели)…", self)
        correct_action.setShortcut(QKeySequence("Ctrl+Alt+L"))
        correct_action.triggered.connect(self._correct_all_text)
        edit_menu.addAction(correct_action)

        tr_menu = menubar.addMenu("&Перевод")
        google_action = QAction("Открыть в Google Chrome…", self)
        google_action.triggered.connect(lambda: self._open_in_translator("google"))
        tr_menu.addAction(google_action)

        yandex_action = QAction("Открыть в Yandex Browser…", self)
        yandex_action.triggered.connect(lambda: self._open_in_translator("yandex"))
        tr_menu.addAction(yandex_action)

        # --- Меню "Вид" ---
        view_menu = menubar.addMenu("&Вид")
        theme_menu = view_menu.addMenu("Тема")

        self._theme_light_action = QAction("Светлая", self)
        self._theme_light_action.setCheckable(True)
        self._theme_light_action.triggered.connect(lambda: self.apply_theme("light"))
        theme_menu.addAction(self._theme_light_action)

        self._theme_dark_action = QAction("Тёмная", self)
        self._theme_dark_action.setCheckable(True)
        self._theme_dark_action.triggered.connect(lambda: self.apply_theme("dark"))
        theme_menu.addAction(self._theme_dark_action)

        self._theme_group = QActionGroup(self)
        self._theme_group.addAction(self._theme_light_action)
        self._theme_group.addAction(self._theme_dark_action)
        self._theme_group.setExclusive(True)

        view_menu.addSeparator()
        settings_action = QAction("Настройки…", self)
        settings_action.setShortcut(QKeySequence.StandardKey.Preferences)
        settings_action.triggered.connect(self._open_settings)
        view_menu.addAction(settings_action)

    def _update_theme_menu(self) -> None:
        """Синхронизирует галочки в меню с текущей темой."""
        self._theme_light_action.setChecked(self._current_theme == "light")
        self._theme_dark_action.setChecked(self._current_theme == "dark")

    def _apply_font_size(self, size: int) -> None:
        """Применить размер шрифта редакторов и сохранить настройку."""
        self._font_size = max(8, min(32, int(size)))
        for editor in self.editors:
            editor.set_font_size(self._font_size)
        QSettings().setValue("ui/font_size", self._font_size)

    def _open_settings(self) -> None:
        """Диалог настроек (пока только размер текста)."""
        dlg = QDialog(self)
        dlg.setWindowTitle("Настройки")
        layout = QFormLayout(dlg)

        spin = QSpinBox(dlg)
        spin.setRange(8, 32)
        spin.setSuffix(" pt")
        spin.setValue(self._font_size)
        spin.valueChanged.connect(self._apply_font_size)
        layout.addRow("Размер текста:", spin)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)

        dlg.exec()

    def _correct_all_text(self) -> None:
        """Применить нормализацию ко всему тексту обеих панелей."""
        # reply = QMessageBox.question(
        #    self,
        #    "Исправить текст",
        #    "Применить правила корректировки ко всему тексту\nоригинала и перевода?",
        #    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        # )
        # if reply != QMessageBox.StandardButton.Yes:
        #    return

        en_path = self._en_path or (
            Path(str(self.current_file_base) + ".en.md")
            if self.current_file_base
            else Path("document.en.md")
        )
        ru_path = self._ru_path or (
            Path(str(self.current_file_base) + ".ru.md")
            if self.current_file_base
            else Path("document.ru.md")
        )

        en_text = self.left_editor.toPlainText()
        ru_text = self.right_editor.toPlainText()
        new_en = normalize_text(en_text, en_path)
        new_ru = normalize_text(ru_text, ru_path)

        self.left_editor._syncing = True
        self.right_editor._syncing = True
        was_en_modified = self.left_editor.document().isModified()
        was_ru_modified = self.right_editor.document().isModified()
        try:
            # Сохранить позиции курсора (блок + столбец + высота на экране)
            en_state = self.left_editor.capture_cursor_state()
            ru_state = self.right_editor.capture_cursor_state()

            self.left_editor.setPlainText(new_en)
            self.right_editor.setPlainText(new_ru)

            # Восстановить курсоры по содержимому блоков и их высоте на экране
            self.left_editor.restore_cursor_state(en_state)
            self.right_editor.restore_cursor_state(ru_state)
        finally:
            self.left_editor._syncing = False
            self.right_editor._syncing = False

        # setPlainText очищает undo-историю и сбрасывает «изменён», поэтому
        # восстанавливаем состояние вручную: правки остаются несохранёнными.
        self.left_editor.document().setModified(was_en_modified or new_en != en_text)
        self.right_editor.document().setModified(was_ru_modified or new_ru != ru_text)
        if hasattr(self, "left_outline"):
            self.left_outline.rebuild(new_en)
            self.right_outline.rebuild(new_ru)
            self._update_active_heading(self.left_editor, self.left_outline)
            self._update_active_heading(self.right_editor, self.right_outline)
        self._update_title()
        self.statusBar().showMessage("Текст исправлен (обе панели)", 4000)

    def _show_find(self) -> None:

        self._open_find_dialog(replace_mode=False)

    def _show_find_replace(self) -> None:
        self._open_find_dialog(replace_mode=True)

    def _open_find_dialog(self, replace_mode: bool = True) -> None:
        if not hasattr(self, "_find_dlg") or self._find_dlg is None:
            self._find_dlg = FindReplaceDialog(self)
        dlg = self._find_dlg

        # запомнить активную панель до открытия диалога
        w = self.focusWidget()
        if w is self.right_editor:
            dlg._active_editor = self.right_editor
        elif w is self.left_editor:
            dlg._active_editor = self.left_editor
        elif dlg._active_editor is None:
            dlg._active_editor = self.left_editor

        if isinstance(w, CodeEditor) and w.textCursor().hasSelection():
            sel = w.textCursor().selectedText().replace(chr(0x2029), chr(10))
            if sel and chr(10) not in sel:
                dlg.find_edit.setEditText(sel)

        dlg.set_replace_mode(replace_mode)
        dlg.find_edit.setFocus()
        # dlg.find_edit.selectAll()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _ensure_en_file(self) -> Path | None:
        """Сохраняет текущий оригинал в .en.md и возвращает путь."""
        en_text = self.left_editor.toPlainText()
        if not en_text.strip():
            QMessageBox.warning(self, "Перевод", "Оригинал (.en.md) пуст.")
            return None

        if self._en_path is not None:
            try:
                self._en_path.write_text(en_text, encoding="utf-8")
                self.left_editor.document().setModified(False)
                self._refresh_disk_fingerprint("en")
                self._update_file_watcher()
                self._update_file_labels()
                return self._en_path
            except Exception as e:
                QMessageBox.critical(
                    self, "Ошибка", f"Не удалось сохранить .en.md:\n{e}"
                )
                return None

        if self.current_file_base:
            p = Path(str(self.current_file_base) + ".en.md")
            try:
                p.write_text(en_text, encoding="utf-8")
                self._en_path = p
                self._refresh_disk_fingerprint("en")
                self._update_file_watcher()
                self._update_file_labels()
                return p
            except Exception as e:
                QMessageBox.critical(self, "Ошибка", f"Не удалось сохранить:\n{e}")
                return None

        # временный файл
        try:
            td = Path(tempfile.gettempdir()) / "parallel_editor"
            td.mkdir(parents=True, exist_ok=True)
            p = td / "original.en.md"
            p.write_text(en_text, encoding="utf-8")
            return p
        except Exception as e:
            QMessageBox.critical(
                self, "Ошибка", f"Не удалось создать временный файл:\n{e}"
            )
            return None

    def _find_browser(self, service: str) -> str | None:
        """Путь к браузеру: google → google-chrome-stable; yandex → yandex-browser-stable."""
        if service == "google":
            candidates = [
                "google-chrome-stable",
                "google-chrome",
                "chromium-browser",
                "chromium",
            ]
        else:
            candidates = [
                "yandex-browser-stable",
                "yandex-browser",
            ]
        for name in candidates:
            path = shutil.which(name)
            if path:
                return path
        return None

    def _open_in_translator(self, service: str) -> None:
        """Открывает .en.md в Chrome (Google) или Yandex Browser.
        service: "google" | "yandex"
        """
        en_path = self._ensure_en_file()
        if en_path is None:
            return
        browser = self._find_browser(service)
        if browser is None:
            if service == "google":
                msg = (
                    "Не найден google-chrome-stable (или google-chrome / chromium).\n"
                    "Установите Google Chrome."
                )
            else:
                msg = (
                    "Не найден yandex-browser-stable (или yandex-browser).\n"
                    "Установите Yandex Browser."
                )
            QMessageBox.warning(self, "Перевод", msg)
            return
        file_url = en_path.resolve().as_uri()
        if service == "google":
            label = "Google Chrome"
        else:
            label = "Yandex Browser"
        try:
            subprocess.Popen(
                [browser, file_url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as e:
            QMessageBox.critical(self, "Ошибка", f"Не удалось запустить {label}:\n{e}")
            return
        self.statusBar().showMessage(f"Открыто в {label}: {en_path.name}", 5000)

    def _export(self, fmt: str) -> None:
        """Экспорт в PDF или EPUB: таблица или построчно."""
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Экспорт в {fmt.upper()}")
        layout = QVBoxLayout(dlg)

        layout.addWidget(QLabel("Формат вёрстки:"))
        radio_table = QRadioButton("Таблица: две колонки (оригинал | перевод)")
        radio_line = QRadioButton("Построчно: оригинал, затем перевод (блоками)")
        radio_table.setChecked(True)
        layout.addWidget(radio_table)
        layout.addWidget(radio_line)

        open_after = QCheckBox("Открыть после сохранения")
        open_after.setChecked(True)
        layout.addWidget(open_after)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)
        layout.addWidget(buttons)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        layout_mode = "table" if radio_table.isChecked() else "interlinear"
        should_open = open_after.isChecked()

        if fmt == "pdf":
            filt = "PDF (*.pdf)"
            default_ext = ".pdf"
        else:
            filt = "EPUB (*.epub)"
            default_ext = ".epub"

        default_name = "parallel"
        if self.current_file_base:
            default_name = Path(self.current_file_base).name
        elif self._en_path:
            default_name = self._en_path.stem.replace(".en", "")

        suffix = "_table" if layout_mode == "table" else "_lines"
        path, _ = QFileDialog.getSaveFileName(
            self,
            f"Сохранить {fmt.upper()}",
            f"{default_name}{suffix}{default_ext}",
            filt,
        )
        if not path:
            return
        if not path.lower().endswith(default_ext):
            path += default_ext

        en_text = self.left_editor.toPlainText()
        ru_text = self.right_editor.toPlainText()
        title = default_name

        try:
            export_file(path, en_text, ru_text, layout=layout_mode, title=title)
        except Exception as e:
            QMessageBox.critical(self, "Ошибка экспорта", str(e))
            return

        self.statusBar().showMessage(f"Экспортировано: {path}", 5000)

        if should_open:
            url = QUrl.fromLocalFile(str(Path(path).resolve()))
            if not QDesktopServices.openUrl(url):
                try:
                    subprocess.Popen(
                        ["xdg-open", path],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                except Exception as e:
                    QMessageBox.warning(
                        self,
                        "Экспорт",
                        f"Файл сохранён, но не удалось открыть:\n{e}",
                    )

    def _sync_paragraph(
        self, editor_idx: int, pos: int, do_scroll: bool = True
    ) -> None:
        """Подсветка строки и пары; выравнивание по Y.
        Пара = тот же абзац по индексу (1↔1) на другой стороне.
        """
        source = self.editors[editor_idx]
        target = self.editors[1 - editor_idx]
        para_idx = source.get_paragraph_index(pos)
        if para_idx < 0:
            return
        target_pos = target.get_paragraph_position(para_idx)
        if target_pos is None:
            self.statusBar().showMessage(
                f"Строка {para_idx + 1}: нет пары на другой стороне"
            )
            target.clear_line_highlight()
            return
        src_para_pos = source.get_paragraph_position(para_idx)
        source_cursor = source.textCursor()
        if src_para_pos is not None:
            source_cursor.setPosition(src_para_pos)
        source_rect = source.cursorRect(source_cursor)
        source_y = source_rect.top()
        target._syncing = True
        target_cursor = QTextCursor(target.document())
        target_cursor.setPosition(target_pos)
        target.setTextCursor(target_cursor)
        # source.highlight_line_at(pos, QColor(200, 230, 255))
        # target.highlight_line_at(target_pos, QColor(200, 245, 200))
        target_rect = target.cursorRect(target_cursor)
        target_y = target_rect.top()
        if do_scroll:
            diff = source_y - target_y
            if abs(diff) > 5:
                line_height = target_rect.height() if target_rect.height() > 0 else 16
                scrollbar = target.verticalScrollBar()
                scroll_units = int(diff / line_height)
                scrollbar.setValue(scrollbar.value() - scroll_units)
        target._syncing = False
        self.statusBar().showMessage(f"Строка {para_idx + 1} выровнена", 2500)

    def _on_text_changed(self, side: str) -> None:
        if side == "en":
            if self.left_editor._syncing:
                return
            # Отложить rebuild оглавления
            self._schedule_outline_rebuild("en")
        else:
            if self.right_editor._syncing:
                return
            self._schedule_outline_rebuild("ru")
        # Заголовок и метки панелей обновляет _on_document_modified(),
        # которому Qt сообщает о смене состояния «изменён».

    def _on_document_modified(self, modified: bool) -> None:
        self._update_title()
        self._update_file_labels()

    def _update_file_labels(self) -> None:
        """Обновить подписи панелей и звёздочку несохранённых правок."""
        en_mark = " *" if self.left_editor.document().isModified() else ""
        ru_mark = " *" if self.right_editor.document().isModified() else ""
        if self._en_path and self._en_path.is_file():
            self.lbl_en.setText(f"Оригинал — {self._en_path.name}{en_mark}")
        else:
            self.lbl_en.setText(f"Оригинал (.en.md){en_mark}")
        if self._ru_path and self._ru_path.is_file():
            self.lbl_ru.setText(f"Перевод — {self._ru_path.name}{ru_mark}")
        else:
            self.lbl_ru.setText(f"Перевод (.ru.md){ru_mark}")

    def _update_active_heading(
        self, editor: CodeEditor, outline: HeadingOutline
    ) -> None:
        pos = editor.textCursor().position()
        outline.highlight_for_position(pos)

    def _goto_heading(self, editor: CodeEditor, pos: int) -> None:
        """Перейти к заголовку по клику в оглавлении."""
        cursor = editor.textCursor()
        cursor.setPosition(pos)
        editor.setTextCursor(cursor)
        editor.centerCursor()
        editor.setFocus()
        editor.paragraph_clicked.emit(editor.editor_idx, pos, True)
        editor.paragraph_clicked.emit(editor.editor_idx, pos, True)

    def _open_files(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Открыть .en.md / .ru.md",
            "",
            "Markdown (*.en.md *.ru.md *.md);;All (*)",
        )
        if not file_path:
            return

        self.open_path(file_path)

    def open_path(self, file_path: str) -> None:
        """Открыть файл по пути (из диалога, аргументов или Finder)."""
        if not file_path:
            return

        # Запомнить позицию текущего файла перед переключением.
        self._save_current_positions()

        p = Path(file_path)
        if not p.is_file():
            QMessageBox.warning(
                self,
                "Файл не найден",
                f"Не удалось открыть файл:\n{file_path}",
            )
            return

        if file_path.endswith(".en.md"):
            base = file_path[:-6]
            self._en_path = p
            self._ru_path = Path(base + ".ru.md")
        elif file_path.endswith(".ru.md"):
            base = file_path[:-6]
            self._ru_path = p
            self._en_path = Path(base + ".en.md")
        else:
            # Одиночный .md (или другой файл): открываем как оригинал.
            # Пара .ru.md подхватывается, если лежит рядом.
            base = None
            self._en_path = p
            self._ru_path = (
                p.with_name(p.name[:-3] + ".ru.md")
                if p.name.endswith(".md")
                else None
            )

        self.current_file_base = base
        self._load_file()
        self._add_recent_file(str(p))

    def _load_file(self) -> None:
        self.left_editor._syncing = True
        self.right_editor._syncing = True

        en_path = (
            Path(self.current_file_base + ".en.md")
            if self.current_file_base
            else self._en_path
        )
        ru_path = (
            Path(self.current_file_base + ".ru.md")
            if self.current_file_base
            else self._ru_path
        )

        if en_path and en_path.exists():
            self.left_editor.setPlainText(en_path.read_text(encoding="utf-8"))
            self._en_path = en_path
            self.left_editor.document().setModified(False)
        else:
            self.left_editor.setPlainText("")
            self.left_editor.document().setModified(False)

        if ru_path and ru_path.exists():
            self.right_editor.setPlainText(ru_path.read_text(encoding="utf-8"))
            self._ru_path = ru_path
            self.right_editor.document().setModified(False)
        else:
            self.right_editor.setPlainText("")
            self.right_editor.document().setModified(False)

        self.left_editor._syncing = False
        self.right_editor._syncing = False
        self._update_file_labels()
        self.left_outline.rebuild(self.left_editor.toPlainText())
        self.right_outline.rebuild(self.right_editor.toPlainText())
        self._restore_current_positions()
        # Запомнить состояние диска и включить слежение за файлами.
        self._refresh_disk_fingerprints()
        self._update_file_watcher()
        self._update_active_heading(self.left_editor, self.left_outline)
        self._update_active_heading(self.right_editor, self.right_outline)
        self._update_title()
        self.statusBar().showMessage("Файлы загружены", 2000)
        self._update_stats()

    def _save_files(self) -> None:
        if not self.current_file_base and not self._en_path:
            self._save_files_as()
            return

        if self.current_file_base:
            en_path = Path(self.current_file_base + ".en.md")
            ru_path = Path(self.current_file_base + ".ru.md")
        else:
            en_path = self._en_path
            ru_path = self._ru_path

        try:
            if en_path:
                en_path.write_text(self.left_editor.toPlainText(), encoding="utf-8")
                self._en_path = en_path
                self.left_editor.document().setModified(False)
            if ru_path:
                ru_path.write_text(self.right_editor.toPlainText(), encoding="utf-8")
                self._ru_path = ru_path
                self.right_editor.document().setModified(False)
        except Exception as e:
            QMessageBox.critical(self, "Ошибка", f"Не удалось сохранить:\n{e}")
            return

        # Свежий хэш исключает ложное срабатывание на собственное сохранение.
        self._refresh_disk_fingerprints()
        self._update_file_watcher()
        self._update_file_labels()
        self._update_title()
        self.statusBar().showMessage("Сохранено", 2000)

    def _save_files_as(self) -> None:
        file_path, _ = QFileDialog.getSaveFileName(
            self, "Сохранить как .en.md", "", "Markdown (*.en.md)"
        )
        if not file_path:
            return
        if file_path.endswith(".en.md"):
            base = file_path[:-6]
        else:
            base = file_path
        self.current_file_base = base
        self._save_files()

    def _bnf_path(self) -> Path | None:
        """book.en.md / book.ru.md → book.bnf"""
        if self.current_file_base:
            base = str(self.current_file_base)
            # base уже без .en.md/.ru.md
            return Path(base + ".bnf")
        if self._en_path:
            p = self._en_path
            name = p.name
            if name.endswith(".en.md"):
                return p.with_name(name[:-6] + ".bnf")
            return p.with_suffix(".bnf")
        return None

    def _load_bnf(self) -> dict:
        path = self._bnf_path()
        if path is None or not path.exists():
            return dict(DEFAULT_BNF)
        try:
            return {**DEFAULT_BNF, **json.loads(path.read_text(encoding="utf-8"))}
        except Exception:
            return dict(DEFAULT_BNF)

    def _save_bnf(self, data: dict) -> bool:
        path = self._bnf_path()
        print("save to file" + str(path))
        if path is None:
            QMessageBox.warning(
                self,
                "Метаданные",
                "Сначала откройте или сохраните пару .en.md / .ru.md.",
            )
            return False
        try:
            path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            self.statusBar().showMessage(f"Метаданные: {path}", 4000)
            return True
        except Exception as e:
            QMessageBox.critical(self, "Ошибка", f"Не удалось сохранить .bnf:\n{e}")
            return False

    def _edit_metadata(self) -> None:
        path = self._bnf_path()
        data = self._load_bnf()
        # имя файла для предзаполнения title/author: «Название [Автор]»
        file_base_name = ""
        if self.current_file_base:
            file_base_name = Path(str(self.current_file_base)).name
        elif self._en_path:
            name = self._en_path.name
            if name.endswith(".en.md"):
                file_base_name = name[:-6]
            else:
                file_base_name = self._en_path.stem
        self.dlg = MetadataDialog(
            self,
            data=data,
            path=str(path) if path else "",
            file_base_name=file_base_name,
        )
        self.dlg.finished.connect(self._on_dialog_finished)
        self.dlg.show()

    def _on_dialog_finished(self, result: int):
        if result != QDialog.DialogCode.Accepted:
            return
        self._save_bnf(self.dlg.result_data())

    def _update_title(self) -> None:
        parts = []
        if self._en_path:
            parts.append(self._en_path.name)
        if self._ru_path:
            parts.append(self._ru_path.name)
        title = "Parallel Markdown Editor"
        if parts:
            title = " | ".join(parts) + " — " + title
        if self._is_modified():
            title = "• " + title
        self.setWindowTitle(title)

    def _is_modified(self) -> bool:
        return (
            self.left_editor.document().isModified()
            or self.right_editor.document().isModified()
        )

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        # На случай пропущенных событий watcher (сетевые ФС, атомарная замена).
        if (
            event.type() == QEvent.Type.ActivationChange
            and self.isActiveWindow()
            and (self._en_path or self._ru_path)
        ):
            self._file_check_timer.start()

    def closeEvent(self, event) -> None:
        # Сохранить позицию текущего файла перед выходом.
        self._positions_timer.stop()
        self._save_current_positions()
        if self._is_modified():
            reply = QMessageBox.question(
                self,
                "Несохранённые изменения",
                "Сохранить перед выходом?",
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
            )
            if reply == QMessageBox.StandardButton.Save:
                self._save_files()
                event.accept()
            elif reply == QMessageBox.StandardButton.Discard:
                event.accept()
            else:
                event.ignore()
        else:
            event.accept()

    # --- Отслеживание внешних изменений файлов -------------------------

    @staticmethod
    def _side_label(side: str) -> str:
        return "Оригинал" if side == "en" else "Перевод"

    def _side_path(self, side: str) -> Path | None:
        return self._en_path if side == "en" else self._ru_path

    def _side_editor(self, side: str) -> CodeEditor:
        return self.left_editor if side == "en" else self.right_editor

    def _side_outline(self, side: str) -> HeadingOutline:
        return self.left_outline if side == "en" else self.right_outline

    @staticmethod
    def _compute_disk_fingerprint(path: Path | None) -> str | None:
        """SHA-256 содержимого файла (None, если файла нет)."""
        if path is None or not path.is_file():
            return None
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None

    def _refresh_disk_fingerprint(self, side: str) -> None:
        self._disk_fingerprints[side] = self._compute_disk_fingerprint(
            self._side_path(side)
        )

    def _refresh_disk_fingerprints(self) -> None:
        for side in ("en", "ru"):
            self._refresh_disk_fingerprint(side)

    def _update_file_watcher(self) -> None:
        """Следить за обоими файлами и их каталогами.

        Каталоги нужны из-за атомарной замены: при ней файл на миг исчезает,
        и QFileSystemWatcher сбрасывает путь.
        """
        wanted: set[str] = set()
        for side in ("en", "ru"):
            path = self._side_path(side)
            if path is None:
                continue
            try:
                wanted.add(str(path.parent.absolute()))
                if path.is_file():
                    wanted.add(str(path.absolute()))
            except OSError:
                continue

        watched = set(self._file_watcher.files())
        watched.update(self._file_watcher.directories())
        for path in watched - wanted:
            self._file_watcher.removePath(path)
        for path in wanted - watched:
            self._file_watcher.addPath(path)

    def _on_watched_path_changed(self, path: str) -> None:
        # События приходят пачками — проверяем с небольшой задержкой.
        self._file_check_timer.start()

    def _check_external_changes(self) -> None:
        if not (self._en_path or self._ru_path):
            return

        changed: list[str] = []
        deleted: list[str] = []
        for side in ("en", "ru"):
            path = self._side_path(side)
            if path is None:
                continue

            current = self._compute_disk_fingerprint(path)
            known = self._disk_fingerprints.get(side)

            if current is None:
                if known is not None:
                    self._disk_fingerprints[side] = None
                    deleted.append(side)
                continue

            if current == known:
                continue

            # Фиксируем новое состояние диска, чтобы не спрашивать повторно.
            self._disk_fingerprints[side] = current
            changed.append(side)

        # Атомарная замена могла снять файл со слежения — восстановим его.
        self._update_file_watcher()

        if deleted:
            names = ", ".join(
                f"«{self._side_path(side).name}»" for side in deleted
            )
            if len(deleted) == 1:
                status = f"Файл удалён с диска: {names}"
                message = f"Файл {names} был удалён или перемещён.\n"
            else:
                status = f"Файлы удалены с диска: {names}"
                message = f"Файлы {names} были удалены или перемещены.\n"
            self.statusBar().showMessage(status, 5000)
            QMessageBox.warning(
                self,
                "Файл удалён",
                message
                + "Текст остался в редакторе — его можно сохранить заново.",
            )
            self._update_file_labels()
            self._update_title()

        for side in changed:
            path = self._side_path(side)
            editor = self._side_editor(side)
            if editor.document().isModified():
                self._prompt_reload_external(side)
            elif self._reload_side_from_disk(side):
                self.statusBar().showMessage(
                    f"Файл изменён на диске — перечитан: {path.name}", 4000
                )

    def _reload_side_from_disk(self, side: str) -> bool:
        """Перечитать одну панель с диска, сохранив позицию курсора."""
        path = self._side_path(side)
        if path is None:
            return False
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as e:
            QMessageBox.warning(
                self,
                "Не удалось прочитать файл",
                f"Не удалось перечитать «{path}»:\n{e}",
            )
            return False

        editor = self._side_editor(side)
        outline = self._side_outline(side)
        editor._syncing = True
        try:
            cursor_state = editor.capture_cursor_state()
            editor.setPlainText(text)
            editor.restore_cursor_state(cursor_state)
        finally:
            editor._syncing = False

        editor.document().setModified(False)
        self._refresh_disk_fingerprint(side)
        self._update_file_watcher()
        outline.rebuild(text)
        self._update_active_heading(editor, outline)
        self._update_outline_status(
            self.left_collapsible if side == "en" else self.right_collapsible, text
        )
        self._update_file_labels()
        self._update_title()
        self._update_stats()
        return True

    def _prompt_reload_external(self, side: str) -> None:
        path = self._side_path(side)
        if path is None:
            return
        label = self._side_label(side)
        box = QMessageBox(self)
        box.setWindowTitle("Файл изменён на диске")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(f"{label} «{path.name}» был изменён другой программой.")
        box.setInformativeText(
            "Перезагрузить его с диска?\n"
            "Несохранённые изменения в редакторе будут потеряны."
        )
        reload_btn = box.addButton("Перезагрузить", QMessageBox.ButtonRole.AcceptRole)
        keep_btn = box.addButton(
            "Оставить мою версию", QMessageBox.ButtonRole.RejectRole
        )
        box.setDefaultButton(keep_btn)
        box.exec()
        if box.clickedButton() is reload_btn:
            if self._reload_side_from_disk(side):
                self.statusBar().showMessage(
                    f"Перечитан с диска: {path.name}", 3000
                )

    def _schedule_outline_rebuild(self, side: str) -> None:
        """Запланировать пересборку оглавления с debounce."""
        if side == "en":
            self._outline_timer_en.start()
        else:
            self._outline_timer_ru.start()

    def _rebuild_left_outline(self) -> None:
        text = self.left_editor.toPlainText()
        self.left_outline.rebuild(text)
        self._update_active_heading(self.left_editor, self.left_outline)
        self._update_outline_status(self.left_collapsible, text)

    def _rebuild_right_outline(self) -> None:
        text = self.right_editor.toPlainText()
        self.right_outline.rebuild(text)
        self._update_active_heading(self.right_editor, self.right_outline)
        self._update_outline_status(self.right_collapsible, text)

    def _update_outline_status(self, collapsible: CollapsibleWidget, text: str) -> None:
        """Показать количество заголовков в статусе сворачиваемой панели."""
        count = len(list(HeadingOutline._ATX_HEADING_RE.finditer(text)))
        count += len(list(HeadingOutline._BOLD_HEADING_RE.finditer(text)))
        if count == 0:
            collapsible.set_status("нет заголовков", "#888888")
        else:
            collapsible.set_status(f"▼ {count}", "#1a73e8")


class ParallelEditorApplication(QApplication):
    """QApplication, принимающий файлы, открытые через Finder (macOS)."""

    def __init__(self, argv: list[str]):
        super().__init__(argv)
        self._window: ParallelEditor | None = None
        self._pending_files: list[str] = []

    def set_window(self, window: ParallelEditor) -> None:
        self._window = window
        pending, self._pending_files = self._pending_files, []
        for path in pending:
            window.open_path(path)

    def event(self, event: QEvent) -> bool:
        if isinstance(event, QFileOpenEvent):
            path = event.file()
            if path:
                if self._window is None:
                    self._pending_files.append(path)
                else:
                    self._window.open_path(path)
            return True
        return super().event(event)


def main():
    app = ParallelEditorApplication(sys.argv)
    app.setStyle("Fusion")
    app.setOrganizationName("Paralline")
    app.setApplicationName("Paralline")
    window = ParallelEditor()
    app.set_window(window)
    window.show()

    for file_path in sys.argv[1:]:
        if not file_path.startswith("-"):
            window.open_path(file_path)
            break

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
