import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import SESSION_KEY, aauthenticate
from django.db import IntegrityError
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.urls import reverse
from pytest_django.asserts import assertContains, assertInHTML, assertNotContains, assertRedirects, assertTemplateUsed
from pytest_django.fixtures import Settings

from accounts.forms import SignUpForm
from accounts.models import EMAIL_TAKEN_MESSAGE, User
from tests.factories import MakeUser
from tests.helpers import USERNAME_TAKEN_MESSAGE

pytestmark = pytest.mark.django_db

STRONG_PASSWORD = 'quiet-harbour-lantern-42'


def signup_data(**overrides: str) -> dict[str, str]:
    return {
        'username': 'casey',
        'email': 'casey@example.com',
        'password1': STRONG_PASSWORD,
        'password2': STRONG_PASSWORD,
    } | overrides


@pytest.mark.parametrize(
    ('url_name', 'template'),
    [('accounts:signup', 'auth/signup.html'), ('accounts:login', 'auth/login.html')],
)
def test_auth_page_renders_project_template(client: Client, url_name: str, template: str) -> None:
    response = client.get(reverse(url_name))

    assert response.status_code == 200
    assertTemplateUsed(response, template)
    assertTemplateUsed(response, 'base.html')


@pytest.mark.parametrize(
    ('url_name', 'other_url_name'),
    [('accounts:signup', 'accounts:login'), ('accounts:login', 'accounts:signup')],
)
def test_auth_page_carries_next_into_form_and_links(client: Client, url_name: str, other_url_name: str) -> None:
    response = client.get(reverse(url_name), {'next': '/events/5/'})

    assertContains(response, '<input type="hidden" name="next" value="/events/5/">', html=True)
    # Once in the header nav, once in the page.
    assertContains(response, f'href="{reverse(other_url_name)}?next=/events/5/"', count=2)
    assertNotContains(response, f'href="{reverse(other_url_name)}"')


@pytest.mark.parametrize('url_name', ['accounts:signup', 'accounts:login'])
def test_auth_page_stays_public_when_login_is_required_by_default(
    client: Client,
    settings: Settings,
    url_name: str,
) -> None:
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, 'django.contrib.auth.middleware.LoginRequiredMiddleware']

    response = client.get(reverse(url_name))

    assert response.status_code == 200


def test_signup_creates_user_and_logs_them_in(client: Client, django_user_model: type[User]) -> None:
    response = client.post(reverse('accounts:signup'), signup_data())

    assertRedirects(response, '/', fetch_redirect_response=False)
    user = django_user_model.objects.get(username='casey')
    assert user.email == 'casey@example.com'
    assert user.check_password(STRONG_PASSWORD)
    assert client.session[SESSION_KEY] == str(user.pk)


def test_signup_stores_username_and_email_lowercased(client: Client, django_user_model: type[User]) -> None:
    client.post(reverse('accounts:signup'), signup_data(username='CaSeY', email='CaSeY@Example.com'))

    assert django_user_model.objects.filter(username='casey', email='casey@example.com').exists()


def test_signup_accepts_longest_username_with_dotted_capital_i(client: Client, django_user_model: type[User]) -> None:
    # 150 characters, the column's limit; lowercasing must not lengthen it.
    response = client.post(reverse('accounts:signup'), signup_data(username='İ' + 'a' * 149))

    assertRedirects(response, '/', fetch_redirect_response=False)
    assert django_user_model.objects.filter(username='i' + 'a' * 149).exists()


def test_signup_hides_passwords_from_error_reports_and_is_never_cached(client: Client) -> None:
    response = client.post(reverse('accounts:signup'), signup_data(password2='mismatch'))

    assert getattr(response.wsgi_request, 'sensitive_post_parameters', None) == ('password1', 'password2')
    assert 'no-store' in response['Cache-Control']


@pytest.mark.parametrize(('next_url', 'expected'), [('/events/5/', '/events/5/'), ('https://evil.example/', '/')])
def test_signup_redirects_to_next_only_if_safe(client: Client, next_url: str, expected: str) -> None:
    response = client.post(reverse('accounts:signup'), signup_data(next=next_url))

    assertRedirects(response, expected, fetch_redirect_response=False)


def test_signup_requires_email(client: Client, django_user_model: type[User]) -> None:
    response = client.post(reverse('accounts:signup'), signup_data(email=''))

    assert response.status_code == 200
    assert response.context['form'].has_error('email', code='required')
    assert not django_user_model.objects.filter(username='casey').exists()


@pytest.mark.parametrize('email', ['casey@example.com', 'CaSeY@example.com'])
def test_signup_rejects_duplicate_email(
    client: Client,
    make_user: MakeUser,
    django_user_model: type[User],
    email: str,
) -> None:
    make_user(username='casey1', email='casey@example.com')

    response = client.post(reverse('accounts:signup'), signup_data(username='casey2', email=email))

    assert response.status_code == 200
    assert response.context['form'].errors == {'email': [EMAIL_TAKEN_MESSAGE]}
    assert not django_user_model.objects.filter(username='casey2').exists()


def test_signup_rejects_duplicate_username_differing_only_in_case(
    client: Client,
    make_user: MakeUser,
    django_user_model: type[User],
) -> None:
    make_user(username='casey')

    response = client.post(reverse('accounts:signup'), signup_data(username='CASEY', email='other@example.com'))

    assert response.status_code == 200
    assert response.context['form'].errors == {'username': [USERNAME_TAKEN_MESSAGE]}
    assert not django_user_model.objects.filter(email='other@example.com').exists()


@pytest.mark.parametrize(
    ('field', 'taken'),
    [
        ('email', {'username': 'racer', 'email': 'casey@example.com'}),
        ('username', {'username': 'casey', 'email': 'racer@example.com'}),
    ],
    ids=['email', 'username'],
)
def test_signup_reports_clash_with_concurrent_signup_on_field(
    client: Client,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    taken: dict[str, str],
) -> None:
    validate = SignUpForm.is_valid

    def validate_then_lose_race(form: SignUpForm) -> bool:
        valid = validate(form)
        if valid:
            make_user(**taken)  # Another signup commits between validation and save.
        return valid

    monkeypatch.setattr(SignUpForm, 'is_valid', validate_then_lose_race)

    response = client.post(reverse('accounts:signup'), signup_data())

    assert response.status_code == 200
    assert list(response.context['form'].errors) == [field]
    assert SESSION_KEY not in client.session


def test_signup_reraises_integrity_error_it_cannot_explain(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def save_breaks_unrelated_constraint(form: SignUpForm, commit: bool = True) -> User:
        raise IntegrityError('some other constraint')

    monkeypatch.setattr(SignUpForm, 'save', save_breaks_unrelated_constraint)

    with pytest.raises(IntegrityError, match='some other constraint'):
        client.post(reverse('accounts:signup'), signup_data())


def test_signup_rejects_weak_password(client: Client, django_user_model: type[User]) -> None:
    response = client.post(reverse('accounts:signup'), signup_data(password1='password', password2='password'))

    assert response.status_code == 200
    assert response.context['form'].has_error('password2', code='password_too_common')
    assert not django_user_model.objects.filter(username='casey').exists()


@pytest.mark.parametrize('method', ['get', 'post'])
def test_signup_redirects_authenticated_user_without_creating_account(
    client: Client,
    make_user: MakeUser,
    django_user_model: type[User],
    method: str,
) -> None:
    user = make_user()
    client.force_login(user)

    response = getattr(client, method)(reverse('accounts:signup'), signup_data(next='/events/5/'))

    assertRedirects(response, '/', fetch_redirect_response=False)
    assert not django_user_model.objects.filter(username='casey').exists()
    assert client.session[SESSION_KEY] == str(user.pk)


def test_login_redirects_to_event_list(client: Client, make_user: MakeUser) -> None:
    user = make_user(password=STRONG_PASSWORD)

    response = client.post(reverse('accounts:login'), {'username': user.username, 'password': STRONG_PASSWORD})

    assertRedirects(response, '/', fetch_redirect_response=False)
    assert client.session[SESSION_KEY] == str(user.pk)


def test_login_ignores_username_case(client: Client, make_user: MakeUser) -> None:
    user = make_user(username='Casey', password=STRONG_PASSWORD)

    response = client.post(reverse('accounts:login'), {'username': 'cASEY', 'password': STRONG_PASSWORD})

    assertRedirects(response, '/', fetch_redirect_response=False)
    assert client.session[SESSION_KEY] == str(user.pk)


def test_async_login_ignores_username_case(make_user: MakeUser) -> None:
    user = make_user(username='Casey', password=STRONG_PASSWORD)

    assert async_to_sync(aauthenticate)(username='cASEY', password=STRONG_PASSWORD) == user


@pytest.mark.parametrize(('next_url', 'expected'), [('/events/5/', '/events/5/'), ('https://evil.example/', '/')])
def test_login_redirects_to_next_only_if_safe(
    client: Client,
    make_user: MakeUser,
    next_url: str,
    expected: str,
) -> None:
    user = make_user(password=STRONG_PASSWORD)

    response = client.post(
        reverse('accounts:login'),
        {'username': user.username, 'password': STRONG_PASSWORD, 'next': next_url},
    )

    assertRedirects(response, expected, fetch_redirect_response=False)


def test_logout_rejects_get(client: Client, make_user: MakeUser) -> None:
    client.force_login(make_user())

    response = client.get(reverse('accounts:logout'))

    assert response.status_code == 405
    assert SESSION_KEY in client.session


def test_logout_post_logs_out_and_redirects_to_event_list(client: Client, make_user: MakeUser) -> None:
    client.force_login(make_user())

    response = client.post(reverse('accounts:logout'))

    assertRedirects(response, '/', fetch_redirect_response=False)
    assert SESSION_KEY not in client.session


def test_nav_offers_logout_to_authenticated_user(rf: RequestFactory, make_user: MakeUser) -> None:
    request = rf.get('/')
    request.user = make_user(username='casey')

    html = render_to_string('base.html', request=request)

    assertInHTML('<span>casey</span>', html)
    assert f'<form method="post" action="{reverse("accounts:logout")}">' in html
    assert 'name="csrfmiddlewaretoken"' in html
    assert f'href="{reverse("accounts:login")}"' not in html
