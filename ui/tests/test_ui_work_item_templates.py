from __future__ import annotations

import pytest

pytest.importorskip('streamlit', reason='Cần streamlit để kiểm tra giao diện.')

from streamlit.testing.v1 import AppTest  # noqa: E402

from ui.views import common  # noqa: E402

PROJECT = 'proj-minishop'
MEMBER = 'ms-user-ha'
TIMEOUT = 30


@pytest.fixture
def backend():
    common.get_backend.clear()
    value = common.get_backend()
    yield value
    common.get_backend.clear()


def _render_templates() -> None:
    from ui.views.work_item_templates import render
    render()


def test_templates_page_creates_and_displays_a_project_template(backend, monkeypatch, tmp_path):
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path))
    token = backend.login_sandbox(MEMBER, PROJECT)
    at = AppTest.from_function(_render_templates, default_timeout=TIMEOUT)
    at.session_state[common.TOKEN_KEY] = token
    at.run()

    assert not at.exception
    assert at.title[0].value == 'Work Item Templates'
    next(button for button in at.button if button.label == 'Thêm template').click().run()
    next(field for field in at.text_input if field.label == 'Tên mẫu *').set_value('Kiểm thử API')
    next(field for field in at.text_input if field.label == 'Từ khóa nhận diện').set_value('api, test')
    next(field for field in at.text_area if field.label == 'Mô tả').set_value('Kiểm tra hành vi API.')
    next(field for field in at.text_area if field.label.startswith('Tiêu chí nghiệm thu')).set_value(
        'Trả về đúng status code.'
    )
    next(button for button in at.button if button.label == 'Lưu template').click().run()

    assert not at.exception, at.exception
    assert any('Kiểm thử API' in str(element.value) for element in at.markdown)
    assert any('status code' in str(element.value) for element in at.markdown)

    next(button for button in at.button if button.label == 'Chỉnh sửa').click().run()
    next(field for field in at.text_input if field.label == 'Tên mẫu *').set_value('Kiểm thử API nâng cao')
    next(button for button in at.button if button.label == 'Lưu template').click().run()
    assert not at.exception, at.exception
    assert any('Kiểm thử API nâng cao' in str(element.value) for element in at.markdown)

    next(button for button in at.button if button.label == 'Xóa').click().run()
    next(button for button in at.button if button.label == 'Xác nhận xóa').click().run()
    assert not at.exception, at.exception
    next(field for field in at.selectbox if field.label == 'Trạng thái').set_value('ARCHIVED').run()
    assert any('Kiểm thử API nâng cao' in str(element.value) for element in at.markdown)
    next(button for button in at.button if button.label == 'Khôi phục').click().run()
    assert not at.exception, at.exception


def test_work_item_templates_is_in_the_shared_navigation():
    from ui.components.sidebar import GROUPS
    from ui.views.layout import NAV

    assert ('work_item_templates', 'Work Item Templates', 'library_books') in NAV
    assert any(('work_item_templates', 'Work Item Templates', 'library_books') in items for _, items in GROUPS)
