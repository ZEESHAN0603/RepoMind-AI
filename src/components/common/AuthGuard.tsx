import { Navigate, Outlet, useLocation } from 'react-router-dom';
import { APP_ROUTES } from '@/constants/routes';
import { useAuthStore } from '@/stores/auth.store';

export function AuthGuard() {
  const isAuthenticated = useAuthStore((state) => state.isAuthenticated);
  const location = useLocation();

  if (!isAuthenticated) {
    const returnTo = `${location.pathname}${location.search}${location.hash}`;
    return (
      <Navigate
        to={APP_ROUTES.LOGIN}
        replace
        state={{ from: returnTo }}
      />
    );
  }

  return <Outlet />;
}
