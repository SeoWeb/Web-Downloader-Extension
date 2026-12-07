import { useEffect } from "react";
import { usePagePocketStore } from "../stores/pagepocketStore";

export function usePagePocket() {
  const {
    cloudStorageEnabled,
    isAuthenticated,
    authUser,
    isAuthLoading,
    authUnreachable,
    setCloudStorageEnabled,
    login,
    register,
    googleLogin,
    logout,
    initializeFromStorage,
    retryAuthInit,
  } = usePagePocketStore();

  const isInitialized = usePagePocketStore(
    (s) => s.isAuthenticated !== undefined,
  );

  useEffect(() => {
    initializeFromStorage();
  }, [initializeFromStorage]);

  return {
    cloudStorageEnabled,
    isAuthenticated,
    authUser,
    isAuthLoading,
    authUnreachable,
    isInitialized,
    setCloudStorageEnabled,
    login,
    register,
    googleLogin,
    logout,
    retryAuthInit,
  };
}
