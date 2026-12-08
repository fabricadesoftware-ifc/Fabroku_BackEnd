from unittest.mock import Mock, patch

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient, APITestCase

from applications.models import App
from identity.models import AllowedEmail, User
from infrastructure.adapters.utils.git_email import verify_git_email
from infrastructure.adapters.utils.oauth_state import consume_oauth_state, generate_oauth_state
from projects.models import Project
from service_mgmt.models import Service


class GitEmailPolicyTests(APITestCase):
    @override_settings(
        AUTH_ALLOWED_EMAIL_DOMAINS=['estudantes.ifc.edu.br'],
        AUTH_ALLOW_ALL_VERIFIED_EMAILS=False,
    )
    def test_default_policy_allows_verified_ifc_student_email(self):
        approved_email = verify_git_email([
            {'email': 'aluno@estudantes.ifc.edu.br', 'verified': True},
        ])

        self.assertEqual(approved_email, 'aluno@estudantes.ifc.edu.br')

    @override_settings(
        AUTH_ALLOWED_EMAIL_DOMAINS=['estudantes.ifc.edu.br'],
        AUTH_ALLOW_ALL_VERIFIED_EMAILS=False,
    )
    def test_default_policy_blocks_unlisted_external_email(self):
        approved_email = verify_git_email([
            {'email': 'pessoa@example.com', 'verified': True},
        ])

        self.assertIsNone(approved_email)

    @override_settings(
        AUTH_ALLOWED_EMAIL_DOMAINS=['estudantes.ifc.edu.br'],
        AUTH_ALLOW_ALL_VERIFIED_EMAILS=False,
    )
    def test_policy_allows_email_registered_in_allowlist(self):
        AllowedEmail.objects.create(email='professor@example.com', is_active=True)

        approved_email = verify_git_email([
            {'email': 'professor@example.com', 'verified': True},
        ])

        self.assertEqual(approved_email, 'professor@example.com')

    @override_settings(AUTH_ALLOWED_EMAIL_DOMAINS=['empresa.com'], AUTH_ALLOW_ALL_VERIFIED_EMAILS=False)
    def test_policy_allows_configured_domain(self):
        approved_email = verify_git_email([
            {'email': 'dev@empresa.com', 'verified': True},
        ])

        self.assertEqual(approved_email, 'dev@empresa.com')

    @override_settings(AUTH_ALLOWED_EMAIL_DOMAINS=[], AUTH_ALLOW_ALL_VERIFIED_EMAILS=True)
    def test_policy_can_allow_any_verified_email(self):
        approved_email = verify_git_email([
            {'email': 'old@example.com', 'verified': True},
            {'email': 'primary@example.com', 'verified': True, 'primary': True},
        ])

        self.assertEqual(approved_email, 'primary@example.com')

    @override_settings(AUTH_ALLOWED_EMAIL_DOMAINS=['empresa.com'], AUTH_ALLOW_ALL_VERIFIED_EMAILS=True)
    def test_policy_never_allows_unverified_email(self):
        approved_email = verify_git_email([
            {'email': 'dev@empresa.com', 'verified': False},
        ])

        self.assertIsNone(approved_email)


class PlatformConfigTests(APITestCase):
    @override_settings(
        FABROKU_ORGANIZATION_NAME='Minha Organizacao',
        FABROKU_PRIVILEGED_ROLE_LABEL='Equipe interna',
        FABROKU_REGULAR_ROLE_LABEL='Usuario',
        FABROKU_APP_DOMAIN_SUFFIX='.apps.example.com',
    )
    def test_platform_config_is_public_and_uses_installation_settings(self):
        response = self.client.get('/api/platform/config/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['organization_name'], 'Minha Organizacao')
        self.assertEqual(response.data['privileged_role_label'], 'Equipe interna')
        self.assertEqual(response.data['regular_role_label'], 'Usuario')
        self.assertEqual(response.data['app_domain_suffix'], '.apps.example.com')


class CliLoginTests(APITestCase):
    """`port` must be validated before it ever reaches a redirect — see
    infrastructure/adapters/utils/oauth_state.py for why."""

    def test_rejects_missing_port(self):
        response = self.client.get('/api/auth/cli/login/')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['error'], 'invalid_port')

    def test_rejects_non_numeric_port(self):
        response = self.client.get('/api/auth/cli/login/', {'port': '1@evil.com'})

        self.assertEqual(response.status_code, 400)

    def test_rejects_out_of_range_port(self):
        response = self.client.get('/api/auth/cli/login/', {'port': '80'})

        self.assertEqual(response.status_code, 400)

    def test_valid_port_redirects_to_github_with_opaque_state(self):
        response = self.client.get('/api/auth/cli/login/', {'port': '9876'})

        self.assertEqual(response.status_code, 302)
        self.assertIn('github.com/login/oauth/authorize', response.url)
        self.assertNotIn('state=cli:', response.url)
        self.assertNotIn('9876', response.url)


class GithubCallbackStateTests(APITestCase):
    """The callback must never trust a `state` it didn't mint itself via
    generate_oauth_state — this is what makes a forged/replayed state harmless."""

    def test_missing_state_redirects_to_frontend_with_error(self):
        response = self.client.get('/api/auth/github/callback/', {'code': 'whatever'})

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(settings.FRONTEND_URL))
        self.assertIn('error=invalid_state', response.url)

    def test_forged_legacy_style_state_is_rejected(self):
        """The old `state=cli:<port>` scheme must no longer be trusted for anything."""
        response = self.client.get(
            '/api/auth/github/callback/', {'code': 'whatever', 'state': 'cli:1@evil.com'}
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn('error=invalid_state', response.url)
        self.assertNotIn('evil.com', response.url)

    def test_reused_state_is_rejected(self):
        state = generate_oauth_state(cli_port=9876)
        consume_oauth_state(state)  # simulate the state already being used once

        response = self.client.get('/api/auth/github/callback/', {'code': 'whatever', 'state': state})

        self.assertEqual(response.status_code, 302)
        self.assertIn('error=invalid_state', response.url)


class GitBranchesEndpointTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='branches@example.com', password='senha123', name='Branches')
        self.user.git_token = 'gh-token'
        self.user.save(update_fields=['git_token'])
        self.client.force_authenticate(user=self.user)

    @staticmethod
    def _github_page(names, status_code=200):
        return Mock(status_code=status_code, json=Mock(return_value=[{'name': name} for name in names]))

    @patch('infrastructure.adapters.utils.git_repos.requests.get')
    def test_lists_branches_across_pages(self, mock_get):
        first_page = [f'feature-{index}' for index in range(100)]
        mock_get.side_effect = [self._github_page(first_page), self._github_page(['main'])]

        response = self.client.get('/api/git/branches', {'repo': 'org/repo'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [*first_page, 'main'])
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(mock_get.call_args.args[0], 'https://api.github.com/repos/org/repo/branches')
        self.assertEqual(mock_get.call_args.kwargs['headers']['Authorization'], 'Bearer gh-token')

    @patch('infrastructure.adapters.utils.git_repos.requests.get')
    def test_rejects_repo_that_is_not_owner_slash_name(self, mock_get):
        for repo in ('', 'semdono', 'org/repo/../../user', 'org/repo?x=1', '../org/repo'):
            response = self.client.get('/api/git/branches', {'repo': repo})
            self.assertEqual(response.status_code, 400, repo)

        mock_get.assert_not_called()

    @patch('infrastructure.adapters.utils.git_repos.requests.get')
    def test_github_refusal_returns_400(self, mock_get):
        mock_get.return_value = self._github_page([], status_code=404)

        response = self.client.get('/api/git/branches', {'repo': 'org/privado'})

        self.assertEqual(response.status_code, 400)

    def test_requires_authentication(self):
        self.client.force_authenticate(user=None)

        response = self.client.get('/api/git/branches', {'repo': 'org/repo'})

        self.assertEqual(response.status_code, 401)


class AdminUnfoldSmokeTests(APITestCase):
    def test_admin_index_renders_with_unfold_navigation(self):
        superuser = User.objects.create_user(
            email='admin-unfold@example.com',
            password='senha123',
            name='Admin Unfold',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(superuser)

        response = self.client.get('/api/admin/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Fabroku')
        self.assertContains(response, 'Plataforma')
        self.assertContains(response, 'Auditoria')


class UserEndpointSecurityTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='user-route-security@example.com',
            password='senha123',
            name='User Route Security',
        )

    def test_anonymous_user_cannot_create_account(self):
        response = self.client.post(
            '/api/auth/users/',
            {'email': 'anonymous-created@example.com', 'name': 'Anonymous'},
            format='json',
        )

        self.assertEqual(response.status_code, 401)
        self.assertFalse(User.objects.filter(email='anonymous-created@example.com').exists())

    def test_authenticated_user_cannot_create_account(self):
        self.client.force_authenticate(user=self.user)

        response = self.client.post(
            '/api/auth/users/',
            {'email': 'authenticated-created@example.com', 'name': 'Authenticated'},
            format='json',
        )

        self.assertEqual(response.status_code, 405)
        self.assertFalse(User.objects.filter(email='authenticated-created@example.com').exists())

    def test_authenticated_user_cannot_modify_or_delete_another_account(self):
        target = User.objects.create_user(
            email='target-route-security@example.com',
            password='senha123',
            name='Target Route Security',
        )
        self.client.force_authenticate(user=self.user)

        patch_response = self.client.patch(
            f'/api/auth/users/{target.id}/',
            {'is_active': False},
            format='json',
        )
        delete_response = self.client.delete(f'/api/auth/users/{target.id}/')

        self.assertEqual(patch_response.status_code, 405)
        self.assertEqual(delete_response.status_code, 405)
        target.refresh_from_db()
        self.assertTrue(target.is_active)


class UserAdminListTests(APITestCase):
    def setUp(self):
        self.client = APIClient()
        self.superuser = User.objects.create_user(
            email='superuser-users@example.com',
            password='senha123',
            name='Superuser Users',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_authenticate(user=self.superuser)
        cache.clear()

    # Cache em memoria: aqui contamos queries de dominio, nao as do DatabaseCache.
    @override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
    def test_admin_list_avoids_n_plus_one_on_quota_counts(self):
        tracked_users = []

        for index in range(9):
            user = User.objects.create_user(
                email=f'user-{index}@example.com',
                password='senha123',
                name=f'User {index}',
            )
            project = Project.objects.create(name=f'Projeto User {index}')
            project.users.add(user)
            app = App.objects.create(
                name=f'app-user-{index}',
                name_dokku=f'app-user-{index}',
                git='https://github.com/org/repo.git',
                branch='main',
                project=project,
                created_by=user,
                status='RUNNING',
            )
            Service.objects.create(
                name=f'db-user-{index}',
                user='postgres',
                password='secret',
                host='localhost',
                port=5432,
                app=app,
                project=project,
                created_by=user,
                service_type='postgres',
                container_name=f'db-user-{index}',
            )
            tracked_users.append(user)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get('/api/auth/users/admin_list/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 10)
        by_email = {item['email']: item for item in response.data}
        tracked_entry = by_email[tracked_users[0].email]
        self.assertEqual(tracked_entry['apps_count'], 1)
        self.assertEqual(tracked_entry['services_count'], 1)
        self.assertLessEqual(len(queries), 4)

    def test_admin_can_promote_and_demote_another_user(self):
        target_user = User.objects.create_user(
            email='target-admin@example.com',
            password='senha123',
            name='Target Admin',
        )

        promote_response = self.client.post(f'/api/auth/users/{target_user.id}/toggle_admin/')

        self.assertEqual(promote_response.status_code, 200)
        self.assertTrue(promote_response.data['is_superuser'])

        target_user.refresh_from_db()
        self.assertTrue(target_user.is_superuser)
        self.assertTrue(target_user.is_staff)

        demote_response = self.client.post(f'/api/auth/users/{target_user.id}/toggle_admin/')

        self.assertEqual(demote_response.status_code, 200)
        self.assertFalse(demote_response.data['is_superuser'])

        target_user.refresh_from_db()
        self.assertFalse(target_user.is_superuser)
        self.assertFalse(target_user.is_staff)

    def test_admin_cannot_change_own_admin_status(self):
        response = self.client.post(f'/api/auth/users/{self.superuser.id}/toggle_admin/')

        self.assertEqual(response.status_code, 400)
        self.assertIn('error', response.data)

        self.superuser.refresh_from_db()
        self.assertTrue(self.superuser.is_superuser)
        self.assertTrue(self.superuser.is_staff)

    def test_admin_can_make_and_remove_fabric_member(self):
        target_user = User.objects.create_user(
            email='target-fabric@example.com',
            password='senha123',
            name='Target Fabric',
        )
        self.assertFalse(target_user.is_fabric)

        promote_response = self.client.post(f'/api/auth/users/{target_user.id}/toggle_fabric/')

        self.assertEqual(promote_response.status_code, 200)
        self.assertTrue(promote_response.data['is_fabric'])
        target_user.refresh_from_db()
        self.assertTrue(target_user.is_fabric)
        self.assertFalse(target_user.is_superuser)

        demote_response = self.client.post(f'/api/auth/users/{target_user.id}/toggle_fabric/')

        self.assertEqual(demote_response.status_code, 200)
        self.assertFalse(demote_response.data['is_fabric'])
        target_user.refresh_from_db()
        self.assertFalse(target_user.is_fabric)

    def test_admin_cannot_change_own_fabric_status(self):
        before = self.superuser.is_fabric
        response = self.client.post(f'/api/auth/users/{self.superuser.id}/toggle_fabric/')

        self.assertEqual(response.status_code, 400)
        self.superuser.refresh_from_db()
        self.assertEqual(self.superuser.is_fabric, before)

    def test_non_admin_cannot_toggle_fabric(self):
        regular = User.objects.create_user(email='regular-fabric@example.com', password='senha123', name='Regular')
        target_user = User.objects.create_user(email='other-fabric@example.com', password='senha123', name='Other')
        self.client.force_authenticate(user=regular)

        response = self.client.post(f'/api/auth/users/{target_user.id}/toggle_fabric/')

        self.assertIn(response.status_code, (403, 404))
        target_user.refresh_from_db()
        self.assertFalse(target_user.is_fabric)

    def test_admin_list_uses_cache_when_nothing_changes(self):
        User.objects.create_user(
            email='cached-user@example.com',
            password='senha123',
            name='Cached User',
        )

        first_response = self.client.get('/api/auth/users/admin_list/')

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(len(first_response.data), 2)

        with patch(
            'core.auth_user.views.UserViewSet._get_admin_queryset',
            side_effect=AssertionError('cache should satisfy the second request'),
        ):
            cached_response = self.client.get('/api/auth/users/admin_list/')

        self.assertEqual(cached_response.status_code, 200)
        self.assertEqual(len(cached_response.data), 2)

    def test_admin_list_cache_is_invalidated_when_user_changes(self):
        initial_response = self.client.get('/api/auth/users/admin_list/')

        self.assertEqual(initial_response.status_code, 200)
        self.assertEqual(len(initial_response.data), 1)

        User.objects.create_user(
            email='new-user-after-cache@example.com',
            password='senha123',
            name='New User After Cache',
        )

        refreshed_response = self.client.get('/api/auth/users/admin_list/')

        self.assertEqual(refreshed_response.status_code, 200)
        self.assertEqual(len(refreshed_response.data), 2)


class TermosAceiteTests(APITestCase):
    """LGPD: aceite dos termos de uso e da política de privacidade."""

    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(email='aluno.termos@test.local', password='senha-123', name='Aluno')

    def _check(self):
        self.client.force_authenticate(user=self.user)
        return self.client.get('/api/auth/check/')

    def test_check_informa_termos_nao_aceitos_por_padrao(self):
        response = self._check()
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.data['user']['termos_aceitos'], False)

    def test_aceitar_termos_grava_versao_e_data(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post('/api/auth/termos/aceitar/')
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.data['termos_aceitos'], True)
        self.assertEqual(response.data['termos_versao'], settings.TERMOS_VERSAO)

        self.user.refresh_from_db()
        self.assertEqual(self.user.termos_versao, settings.TERMOS_VERSAO)
        self.assertIsNotNone(self.user.termos_aceitos_em)
        self.assertIs(self._check().data['user']['termos_aceitos'], True)

    def test_termos_versao_antiga_nao_conta(self):
        User.objects.filter(id=self.user.id).update(termos_versao='2025-01')
        self.assertIs(self._check().data['user']['termos_aceitos'], False)

    def test_aceitar_termos_exige_login(self):
        response = self.client.post('/api/auth/termos/aceitar/')
        self.assertIn(response.status_code, (401, 403))
        self.user.refresh_from_db()
        self.assertIsNone(self.user.termos_aceitos_em)
