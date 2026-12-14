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
    googleLogin,
    logout,
    retryAuthInit,
  };
}
