import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Checkbox } from "./Checkbox";
import { CheckedState } from "@radix-ui/react-checkbox";
import {
  Download,
  Settings,
  Image as ImageIcon,
  Link as LinkIcon,
  FileCode,
  FileText,
  Layout,
  File,
  ChevronDown,
  ChevronUp,
  Globe,
  CloudOff,
} from "lucide-react";
import cn from "classnames";

import {
  useFilterOptions,
  useDownloadOptions,
  useStorageStatus,
} from "../hooks/useFilterOptions";
import { isTextOnlyDownload } from "../types/filterTypes";
import { IS_PAGEPOCKET_AVAILABLE } from "../common/pagepocket-mode";
import { PagePocketToggle } from "./PagePocketToggle";
import { usePagePocket } from "../hooks/usePagePocket";

/**
 * Hardcoded English on purpose (text-native-downloads D7): a short visible
 * hint on the toggles that do not apply to text-only downloads.
 */
const TEXT_ONLY_HINT = "Not applicable to text-only downloads";

export default function Filter({
  download,
}: {
  download: (options: {
    downloadHTML: boolean;
    downloadImages: boolean;
    downloadLinks: boolean;
    downloadAssets: boolean;
    downloadContentAsText: boolean;
    downloadContentAsMarkdown: boolean;
    downloadDocuments: boolean;
    singleFile: boolean;
  }) => void;
  tabUrl: string;
}) {
  const { t } = useTranslation();
  const [showAdvanced, setShowAdvanced] = useState(false);

  const {
    options,
    isLoading,
    setDownloadHTML,
    setDownloadImages,
    setDownloadAssets,
    setDownloadContentAsText,
    setDownloadContentAsMarkdown,
    setDownloadDocuments,
    setSingleFile,
    setDownloadLinksFullScraping,
    setLinkedPagesMaxCount,
    setLinkedPagesDelay,
    setLinkedPagesIncludeExternal,
    setAlwaysAskWhereToSave,
  } = useFilterOptions();

  const downloadOptions = useDownloadOptions();
  const { isLoadingFromStorage } = useStorageStatus();

  // (extension-upgrade-cloud-mode-ux D1 / task 1.4) Auth init failed with a
  // transient error — show the non-blocking banner (Download stays usable,
  // ZIP-only) with a Retry that re-runs auth initialization.
  const { cloudStorageEnabled, authUnreachable, retryAuthInit } =
    usePagePocket();

  // text-native-downloads D7: HTML off + a text format on = text-only
  // download. The images/assets/documents/single-file toggles are
  // inapplicable then — disabled (not hidden) with a hint; their stored
  // values are neutralized in the outgoing options (useDownloadOptions).
  const isTextOnly = isTextOnlyDownload(options);

  const handleDownload = async () => {
    download(downloadOptions);
  };

  const handleDownloadHTMLChange = (checked: CheckedState) => {
    const isChecked = !!checked;

    if (
      !isChecked &&
      !options.downloadImages &&
      !options.downloadLinks &&
      !options.downloadAssets &&
      !options.downloadContentAsText &&
      !options.downloadContentAsMarkdown &&
      !options.downloadDocuments
    ) {
      setDownloadContentAsText(true);
    }

    setDownloadHTML(isChecked);
    if (isChecked) {
      setDownloadImages(true);
      setDownloadAssets(true);
    } else {
      // Keep crawling (fullScraping) available: a text-only download may
      // still legitimately crawl linked pages. Only assets are forced off
      // (there is no HTML to attach them to).
      setDownloadAssets(false);
    }
  };

  const handleSingleFileChange = (checked: CheckedState) => {
    const isChecked = !!checked;
    if (isChecked) {
      // Single-file output is one self-contained HTML file, so HTML must
      // stay on — unchecking it would send the server into text-only
      // assembly, which has no text sources and fails. Images and assets
      // must be collected too: the server inlines them as base64 data URIs,
      // and without the uploads the single file has broken references.
      setDownloadHTML(true);
      setDownloadImages(true);
      setDownloadAssets(true);
      setDownloadContentAsText(false);
      setDownloadContentAsMarkdown(false);
      setDownloadDocuments(false);
      // One file means no crawling of linked pages.
      setDownloadLinksFullScraping(false);
    }
    setSingleFile(isChecked);
  };

  const handleFullWebsiteChange = (checked: CheckedState) => {
    const isChecked = !!checked;
    if (isChecked) {
      setSingleFile(false);
      setDownloadHTML(true);
      setDownloadImages(true);
      setDownloadAssets(true);
      setDownloadLinksFullScraping(true);
    } else {
      setDownloadLinksFullScraping(false);
    }
  };

  if (isLoading || isLoadingFromStorage) {
    return (
      <div className="p-4 space-y-4">
        <div className="h-12 bg-slate-200 rounded animate-pulse" />
        <div className="h-32 bg-slate-100 rounded animate-pulse" />
      </div>
    );
  }

  return (
    <div className="animate-fade-in space-y-6">
      {/* Main Action Area */}
      <div className="card p-6 bg-gradient-to-br from-white to-slate-50 border-slate-200">
        <button
          onClick={handleDownload}
          className="btn-primary w-full flex items-center justify-center gap-3 text-lg py-4 shadow-lg shadow-indigo-500/20 hover:shadow-indigo-500/30 transform hover:-translate-y-0.5 transition-all cursor-pointer"
        >
          <Download className="w-6 h-6" />
          <span>{t("filter.startDownload")}</span>
        </button>

        <p className="text-center text-xs text-slate-500 mt-3">
          {options.singleFile
            ? t("filter.singleFileDescription")
            : t("filter.zipDescription")}
        </p>
      </div>

      {/* (extension-upgrade-cloud-mode-ux D1 / task 1.4) Non-blocking amber
          banner when PagePocket could not be reached during auth init —
          the download form stays in front and downloads run as ZIP only. */}
      {IS_PAGEPOCKET_AVAILABLE && cloudStorageEnabled && authUnreachable && (
        <div
          role="status"
          className="flex items-center justify-between gap-3 p-3 bg-amber-50 border border-amber-200 rounded-lg text-sm text-amber-800"
        >
          <span className="flex items-center gap-2 min-w-0">
            <CloudOff className="w-4 h-4 shrink-0 text-amber-500" />
            <span className="min-w-0">
              {t("pagepocketToggle.unreachableBanner")}
            </span>
          </span>
          <button
            onClick={() => void retryAuthInit()}
            className="shrink-0 text-xs font-medium text-amber-900 underline hover:text-amber-700 cursor-pointer"
          >
            {t("pagepocketToggle.retryAuth")}
          </button>
        </div>
      )}

      {/* Configuration Section */}
      <div className="card overflow-hidden">
        <button
          onClick={() => setShowAdvanced(!showAdvanced)}
          aria-expanded={showAdvanced}
          aria-controls="filter-advanced-config"
          className="w-full flex items-center justify-between p-4 bg-slate-50 border-b border-slate-100 hover:bg-slate-100 transition-colors text-slate-700 font-medium cursor-pointer"
        >
          <div className="flex items-center gap-2">
            <Settings className="w-4 h-4 text-slate-500" />
            <span>{t("filter.configuration")}</span>
          </div>
          {showAdvanced ? (
            <ChevronUp className="w-4 h-4" />
          ) : (
            <ChevronDown className="w-4 h-4" />
          )}
        </button>

        {/* (5.6) Collapsed content is removed from the DOM via `hidden` so
            its controls are not focusable while collapsed. */}
        <div id="filter-advanced-config" hidden={!showAdvanced}>
          <div
            className={cn(
              "transition-all duration-300 ease-in-out",
              showAdvanced ? "max-h-[800px] opacity-100" : "max-h-0 opacity-0",
            )}
          >
            <div className="p-4 space-y-4 bg-white">
              {/* Cloud Storage Toggle */}
              {IS_PAGEPOCKET_AVAILABLE && <PagePocketToggle />}

              {/* Mode Selection */}
              <div className="p-3 bg-slate-50 rounded-lg border border-slate-100 mb-2">
                <div className="flex items-center gap-3">
                  <Checkbox
                    id="fullWebsite"
                    checked={
                      !!(
                        options.downloadHTML &&
                        options.downloadAssets &&
                        options.downloadLinksFullScraping
                      )
                    }
                    onCheckedChange={handleFullWebsiteChange}
                  />
                  <label
                    htmlFor="fullWebsite"
                    className="flex-1 cursor-pointer"
                  >
                    <div className="font-medium text-slate-900">
                      {t("filter.fullWebsite")}
                    </div>
                    <div className="text-xs text-slate-500">
                      {t("filter.fullWebsiteDescription")}
                    </div>
                  </label>
                  <Globe className="w-5 h-5 text-slate-400" />
                </div>
              </div>

              {/* Mode Selection */}
              <div className="p-3 bg-slate-50 rounded-lg border border-slate-100">
                <div className="flex items-center gap-3">
                  <Checkbox
                    id="singleFile"
                    checked={options.singleFile}
                    onCheckedChange={handleSingleFileChange}
                    disabled={isTextOnly}
                  />
                  <label htmlFor="singleFile" className="flex-1 cursor-pointer">
                    <div className="font-medium text-slate-900">
                      {t("filter.singleFile")}
                    </div>
                    <div className="text-xs text-slate-500">
                      {t("filter.singleFileDescription")}
                    </div>
                    {isTextOnly && (
                      <div className="text-xs text-slate-400 mt-1">
                        {TEXT_ONLY_HINT}
                      </div>
                    )}
                  </label>
                  <File className="w-5 h-5 text-slate-400" />
                </div>
              </div>

              <OptionItem
                id="alwaysAskWhereToSave"
                checked={options.alwaysAskWhereToSave ?? true}
                onChange={(c: any) => setAlwaysAskWhereToSave(!!c)}
                label={t("filter.alwaysAskWhereToSave")}
                icon={<Settings className="w-4 h-4" />}
              />

              <div className="border-t border-slate-100 my-2" />

              {/* Granular Options */}
              <div
                className={cn(
                  "space-y-3",
                  options.singleFile && "opacity-50 pointer-events-none",
                )}
              >
                <OptionItem
                  id="downloadHTML"
                  checked={options.downloadHTML}
                  onChange={handleDownloadHTMLChange}
                  label={t("filter.downloadHTML")}
                  icon={<Layout className="w-4 h-4" />}
                />

                <OptionItem
                  id="downloadImages"
                  checked={options.downloadImages}
                  onChange={(c: any) => setDownloadImages(!!c)}
                  label={t("filter.downloadImages")}
                  icon={<ImageIcon className="w-4 h-4" />}
                  disabled={isTextOnly}
                  hint={TEXT_ONLY_HINT}
                />

                <OptionItem
                  id="downloadAssets"
                  checked={options.downloadAssets}
                  onChange={(c: any) => setDownloadAssets(!!c)}
                  label={t("filter.downloadAssets")}
                  icon={<FileCode className="w-4 h-4" />}
                  disabled={isTextOnly}
                  hint={TEXT_ONLY_HINT}
                />

                <OptionItem
                  id="downloadDocuments"
                  checked={options.downloadDocuments}
                  onChange={(c: any) => setDownloadDocuments(!!c)}
                  label={t("filter.downloadDocuments")}
                  icon={<File className="w-4 h-4" />}
                  disabled={isTextOnly}
                  hint={TEXT_ONLY_HINT}
                />

                <OptionItem
                  id="downloadContentAsText"
                  checked={options.downloadContentAsText}
                  onChange={(c: any) => setDownloadContentAsText(!!c)}
                  label={t("filter.downloadContentAsText")}
                  icon={<FileText className="w-4 h-4" />}
                />

                <OptionItem
                  id="downloadContentAsMarkdown"
                  checked={options.downloadContentAsMarkdown ?? false}
                  onChange={(c: any) => setDownloadContentAsMarkdown(!!c)}
                  label={t("filter.downloadContentAsMarkdown")}
                  icon={<FileText className="w-4 h-4" />}
                />

                {/* Full Scraping — first-level crawl toggle. Replaces the old
                    "Download links" checkbox: crawling now always runs the
                    linked-page scraper (no simple-fetch mode). */}
                <OptionItem
                  id="downloadLinksFullScraping"
                  checked={options.downloadLinksFullScraping || false}
                  onChange={(c: any) => setDownloadLinksFullScraping(!!c)}
                  label={t("filter.fullScraping")}
                  info={t("filter.fullScrapingInfo")}
                  icon={<LinkIcon className="w-4 h-4" />}
                />

                {options.downloadLinksFullScraping && (
                  <div className="mt-2 space-y-3">
                    <div className="p-3 bg-blue-50 rounded border border-blue-100 space-y-3">
                      {/* Max Pages */}
                      <div>
                        <label className="text-xs font-medium text-blue-900 block mb-1">
                          {t("filter.maxPages")}:{" "}
                          {options.linkedPagesMaxCount || 500}
                        </label>
                        <input
                          type="range"
                          min="10"
                          max="500"
                          step="10"
                          value={options.linkedPagesMaxCount || 200}
                          onChange={(e) =>
                            setLinkedPagesMaxCount(parseInt(e.target.value))
                          }
                          className="w-full h-2 bg-blue-200 rounded-lg appearance-none cursor-pointer"
                        />
                      </div>

                      {/* Delay Between Pages */}
                      <div>
                        <label className="text-xs font-medium text-blue-900 block mb-1">
                          {t("filter.pageDelay")}:{" "}
                          {options.linkedPagesDelay || 500}ms
                        </label>
                        <input
                          type="range"
                          min="0"
                          max="2000"
                          step="100"
                          value={options.linkedPagesDelay || 500}
                          onChange={(e) =>
                            setLinkedPagesDelay(parseInt(e.target.value))
                          }
                          className="w-full h-2 bg-blue-200 rounded-lg appearance-none cursor-pointer"
                        />
                      </div>

                      {/* Include External Links */}
                      <div className="flex items-center gap-2">
                        <Checkbox
                          id="linkedPagesIncludeExternal"
                          checked={options.linkedPagesIncludeExternal || false}
                          onCheckedChange={(c: any) =>
                            setLinkedPagesIncludeExternal(!!c)
                          }
                        />
                        <label
                          htmlFor="linkedPagesIncludeExternal"
                          className="text-xs text-blue-900 cursor-pointer"
                        >
                          {t("filter.includeExternal")}
                        </label>
                      </div>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

function OptionItem({
  id,
  checked,
  onChange,
  label,
  info,
  icon,
  disabled,
  hint,
}: any) {
  return (
    <div>
      <div className="flex items-center gap-3 group">
        <Checkbox
          id={id}
          checked={checked}
          onCheckedChange={onChange}
          disabled={disabled}
        />
        <label
          htmlFor={id}
          className={cn(
            "flex-1 flex items-center gap-2 select-none",
            disabled ? "cursor-not-allowed" : "cursor-pointer",
          )}
        >
          <span className="text-slate-400 group-hover:text-brand transition-colors">
            {icon}
          </span>
          <span className="text-sm font-medium text-slate-700 group-hover:text-slate-900 transition-colors">
            {label}
          </span>
        </label>
      </div>
      {/* text-native-downloads D7: visible hint on disabled toggles */}
      {disabled && hint ? (
        <div className="text-xs text-slate-400 mt-1 ml-7">{hint}</div>
      ) : null}
      {/* Optional one-line description (e.g. the fullScraping info text) */}
      {info ? (
        <div className="text-xs text-slate-500 mt-1 ml-7">{info}</div>
      ) : null}
    </div>
  );
}
