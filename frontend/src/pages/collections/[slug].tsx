/**
 * Collection Page — /collections/[slug]
 * Renders a hero banner and a filtered event grid for a curated collection.
 */

import { useState, useEffect, useCallback, useRef, useMemo } from 'react';
import { useRouter } from 'next/router';
import Head from 'next/head';
import Link from 'next/link';
import { collectionsAPI, API_BASE_URL } from '@/lib/api';
import { getDateRangeFromFilter } from '@/lib/dateUtils';
import { EventList } from '@/components/events/EventList';
import { eventDateContext } from '@/lib/eventDateDisplay';
import { Spinner } from '@/components/common/Spinner';
import { DateFilterPills } from '@/components/events/DateFilterPills';
import { CategoryFilterPills } from '@/components/categories/CategoryFilterPills';
import type { Metadata, GetServerSideProps } from 'next';
import type { Collection, EventResponse } from '@/types';
import { optimizeImage } from '@/utils/imageOptimizer';

const EVENTS_PER_PAGE = 24;

// The server owns collection matching. Only relative dates need the visitor's timezone.
function collectionDates(collection: Collection | null) {
    const params = collection?.filter_params || {};
    const relative = params.date && params.date !== 'custom'
        ? getDateRangeFromFilter(params.date, params.date_from, params.date_to) : {};
    return {
        date_from: collection?.fixed_start_date || params.date_from || relative.date_from,
        date_to: collection?.fixed_end_date || params.date_to || relative.date_to,
    };
}

export interface CollectionPageProps {
    initialCollection?: Collection | null;
    meta?: {
        title: string;
        description: string;
        url: string;
        image: string;
        type: string;
    };
}

/**
 * Resolves fully-qualified preview image URL for Open Graph and Twitter Cards.
 * Priority:
 * 1. Collection-specific logo or hero banner (image_url, featured_image, logo_url)
 * 2. Absolute URL formatting (protocol + domain)
 * 3. Site-wide default fallback
 */
export function resolveCollectionOgImage(
    collection: Collection | null | undefined,
    siteUrl: string = 'https://highlandeventshub.co.uk'
): string {
    const rawImage = collection?.image_url || collection?.featured_image || collection?.logo_url;
    if (!rawImage) {
        return `${siteUrl}/images/og-preview.jpg?v=3`;
    }

    const optimized = optimizeImage(rawImage, 'og');
    if (!optimized) {
        return `${siteUrl}/images/og-preview.jpg?v=3`;
    }

    if (optimized.startsWith('http://') || optimized.startsWith('https://')) {
        return optimized;
    }

    const cleanPath = optimized.startsWith('/') ? optimized : `/${optimized}`;
    return `${siteUrl}${cleanPath}`;
}

/**
 * Fetch a single collection by slug directly from the backend API.
 */
export async function getCollectionBySlug(slug: string): Promise<Collection | null> {
    try {
        const apiUrl = process.env.INTERNAL_API_URL || process.env.NEXT_PUBLIC_API_URL || 'http://127.0.0.1:8003';
        const res = await fetch(`${apiUrl}/api/collections/slug/${slug}`);
        if (res.ok) {
            return await res.json();
        }
        return await collectionsAPI.getBySlug(slug);
    } catch {
        try {
            return await collectionsAPI.getBySlug(slug);
        } catch {
            return null;
        }
    }
}

/**
 * Dynamic metadata generation for Next.js / social share indexers.
 */
export async function generateMetadata({
    params
}: {
    params: { slug: string };
}): Promise<Metadata> {
    const siteUrl = (process.env.NEXT_PUBLIC_BASE_URL || 'https://highlandeventshub.co.uk').replace(/\/$/, '');
    const collection = await getCollectionBySlug(params.slug);
    if (!collection) {
        return {
            alternates: {
                canonical: `${siteUrl}/collections/${params.slug}`
            }
        };
    }

    const imageUrl = resolveCollectionOgImage(collection, siteUrl);
    const title = `${collection.seo_title || collection.title} | Highland Events Hub`;
    const description = (
        collection.seo_description ||
        collection.subtitle ||
        collection.meta_description ||
        collection.description ||
        'Curated collection of events across the Scottish Highlands on Highland Events Hub.'
    ).trim();

    return {
        title,
        description,
        alternates: {
            canonical: `${siteUrl}/collections/${params.slug}`
        },
        openGraph: {
            title: collection.title,
            description: collection.subtitle || collection.description || description,
            url: `${siteUrl}/collections/${params.slug}`,
            siteName: 'Highland Events Hub',
            images: [
                {
                    url: imageUrl,
                    width: 1200,
                    height: 630,
                    alt: collection.title,
                },
            ],
            type: 'website',
        },
        twitter: {
            card: 'summary_large_image',
            title: collection.title,
            description: collection.subtitle || collection.description || description,
            images: [imageUrl],
        },
    };
}


export default function CollectionPage({ initialCollection }: CollectionPageProps) {
    const router = useRouter();
    const { slug } = router.query;

    // Collection state
    const [collection, setCollection] = useState<Collection | null>(initialCollection || null);
    const [collectionLoading, setCollectionLoading] = useState(!initialCollection);
    const [notFound, setNotFound] = useState(false);

    // Events state
    const [events, setEvents] = useState<EventResponse[]>([]);
    const [total, setTotal] = useState(0);
    const [eventsLoading, setEventsLoading] = useState(false);
    const [eventsError, setEventsError] = useState<string | null>(null);
    const dates = useMemo(() => collectionDates(collection), [collection]);

    // Client-side filter state
    const [selectedCategoryId, setSelectedCategoryId] = useState<number | string | null>(null);
    const [selectedDateFilter, setSelectedDateFilter] = useState<string>('all'); // 'all', 'today', 'weekend'
    const [selectedVenue, setSelectedVenue] = useState<string | 'all'>('all');

    // Extract alphabetized unique venue names for the collection dropdown.
    // Uses pre-aggregated collection.venues if available, falling back to loaded events.
    const uniqueVenues = useMemo(() => {
        if (!collection?.enable_venue_filter) return [];
        if (collection.venues && collection.venues.length > 0) {
            return collection.venues.map(v => v.name).filter(Boolean);
        }
        const venuesSet = new Set<string>();
        events.forEach(event => {
            const venueName = event.venue_name || event.venue?.name;
            if (venueName && venueName.trim()) {
                venuesSet.add(venueName.trim());
            }
        });
        return Array.from(venuesSet).sort((a, b) => a.localeCompare(b));
    }, [collection?.enable_venue_filter, collection?.venues, events]);

    // Combined client-side in-memory filter on the loaded events array
    const displayedEvents = useMemo(() => {
        return events.filter(event => {
            // Venue filter
            if (selectedVenue && selectedVenue !== 'all') {
                const venueName = event.venue_name || event.venue?.name;
                if (venueName !== selectedVenue) {
                    return false;
                }
            }

            // Category filter
            if (selectedCategoryId !== null && selectedCategoryId !== undefined) {
                const target = String(selectedCategoryId);
                const matchesId = event.category_id && String(event.category_id) === target;
                const matchesCatId = event.category?.id && String(event.category.id) === target;
                const matchesSlug = event.category?.slug && String(event.category.slug) === target;
                if (!matchesId && !matchesCatId && !matchesSlug) {
                    return false;
                }
            }

            // Date filter
            if (selectedDateFilter && selectedDateFilter !== 'all') {
                const filterKey = selectedDateFilter === 'this-weekend' ? 'weekend' : selectedDateFilter;
                const range = getDateRangeFromFilter(filterKey);
                if (range.date_from && range.date_to) {
                    const eventStart = new Date(event.date_start);
                    const rangeFrom = new Date(range.date_from);
                    const rangeTo = new Date(range.date_to);

                    const matchesStart = eventStart >= rangeFrom && eventStart <= rangeTo;
                    const matchesOverlap = event.date_end
                        ? (eventStart <= rangeTo && new Date(event.date_end) >= rangeFrom)
                        : matchesStart;

                    if (!matchesStart && !matchesOverlap) {
                        return false;
                    }
                }
            }

            return true;
        });
    }, [events, selectedCategoryId, selectedDateFilter, selectedVenue]);

    const siteUrl = (process.env.NEXT_PUBLIC_BASE_URL || 'https://highlandeventshub.co.uk').replace(/\/$/, '');
    const currentSlug = collection?.slug || (typeof slug === 'string' ? slug : '');
    const canonicalUrl = currentSlug ? `${siteUrl}/collections/${currentSlug}` : '';
    const ogTitle = collection?.seo_title || collection?.title || 'Curated Collection';
    const pageTitle = `${ogTitle} | Highland Events Hub`;
    const metaDescription = (
        collection?.seo_description ||
        collection?.subtitle ||
        collection?.meta_description ||
        collection?.description ||
        'Curated collection of events across the Scottish Highlands on Highland Events Hub.'
    ).trim();
    const ogImage = resolveCollectionOgImage(collection, siteUrl);

    // Infinite scroll
    const loadMoreRef = useRef<HTMLDivElement>(null);
    const [isLoadingMore, setIsLoadingMore] = useState(false);

    const requestId = useRef(0);

    // Fetch collection by slug (fallback/hydration if not provided via SSR or if route changes)
    useEffect(() => {
        if (!router.isReady || !slug) return;
        if (collection && collection.slug === slug) {
            setCollectionLoading(false);
            return;
        }

        const fetchCollection = async () => {
            setCollectionLoading(true);
            setNotFound(false);
            try {
                const data = await collectionsAPI.getBySlug(slug as string);
                setCollection(data);
            } catch (err: any) {
                if (err?.status === 404 || err?.message?.includes('404')) {
                    setNotFound(true);
                } else {
                    setNotFound(true);
                }
            } finally {
                setCollectionLoading(false);
            }
        };

        fetchCollection();
    }, [router.isReady, slug]);

    // Track collection view on mount with sessionStorage deduplication
    useEffect(() => {
        if (!collection?.id) return;
        const sessionKey = `has_viewed_col_${collection.id}`;
        try {
            if (!sessionStorage.getItem(sessionKey)) {
                sessionStorage.setItem(sessionKey, '1');
                collectionsAPI.trackView(collection.id).catch(err => {
                    console.error('Failed to track collection view:', err);
                });
            }
        } catch {
            collectionsAPI.trackView(collection.id).catch(() => {});
        }
    }, [collection?.id]);

    const handleExternalLinkClick = useCallback(() => {
        if (!collection?.id) return;
        const baseUrl = (process.env.NEXT_PUBLIC_API_URL || API_BASE_URL || '').replace(/\/$/, '');
        const trackingUrl = `${baseUrl}/api/collections/${collection.id}/track-click/`;

        try {
            if (typeof window !== 'undefined' && typeof window.fetch === 'function') {
                window.fetch(trackingUrl, {
                    method: 'POST',
                    keepalive: true,
                    mode: 'cors',
                    headers: { 'Content-Type': 'application/json' },
                }).catch(() => {
                    if (typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
                        navigator.sendBeacon(trackingUrl);
                    }
                });
            } else if (typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
                navigator.sendBeacon(trackingUrl);
            } else {
                collectionsAPI.trackClick(collection.id).catch(() => {});
            }
        } catch {
            // Non-blocking catch to ensure external navigation is never interrupted
        }
    }, [collection?.id]);

    const fetchEvents = useCallback(async (skip = 0) => {
        if (!currentSlug) return;
        const request = ++requestId.current;
        if (skip) {
            setIsLoadingMore(true);
        } else {
            setEventsLoading(true);
            setEvents([]);
            setTotal(0);
        }
        setEventsError(null);
        try {
            const response = await collectionsAPI.getEvents(currentSlug, {
                cards: true, limit: EVENTS_PER_PAGE, skip, ...dates,
            });
            if (request !== requestId.current) return;
            setEvents(prev => skip ? [...prev, ...response.events] : response.events);
            setTotal(response.total);
        } catch (err) {
            if (request === requestId.current) {
                setEventsError(err instanceof Error ? err.message : 'Failed to fetch events');
            }
        } finally {
            if (request === requestId.current) {
                setEventsLoading(false);
                setIsLoadingMore(false);
            }
        }
    }, [currentSlug, dates]);

    useEffect(() => {
        if (!collection) return;
        fetchEvents();
        return () => { requestId.current++; };
    }, [collection, fetchEvents]);

    // Infinite scroll observer
    useEffect(() => {
        const hasMore = events.length < total;
        if (!loadMoreRef.current || isLoadingMore || eventsLoading || !hasMore) return;

        const observer = new IntersectionObserver(
            (entries) => {
                if (entries[0].isIntersecting && hasMore && !isLoadingMore) {
                    fetchEvents(events.length);
                }
            },
            { threshold: 0.1, rootMargin: '100px' }
        );

        observer.observe(loadMoreRef.current);
        return () => observer.disconnect();
    }, [events.length, total, isLoadingMore, eventsLoading, fetchEvents]);

    const hasMore = events.length < total;

    // --- Loading state ---
    if (collectionLoading) {
        return (
            <div className="min-h-screen flex items-center justify-center bg-gray-50">
                <Spinner size="lg" />
            </div>
        );
    }

    // --- 404 state ---
    if (notFound || !collection) {
        return (
            <div className="min-h-screen flex flex-col items-center justify-center bg-gray-50 px-4">
                <svg className="w-20 h-20 text-gray-300 mb-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5}
                        d="M9.172 16.172a4 4 0 015.656 0M9 10h.01M15 10h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
                </svg>
                <h1 className="text-2xl font-bold text-gray-900 mb-2">Collection Not Found</h1>
                <p className="text-gray-600 mb-6">This collection may have been removed or doesn&apos;t exist.</p>
                <Link
                    href="/"
                    className="px-6 py-3 bg-emerald-600 text-white rounded-lg hover:bg-emerald-700 transition-colors font-medium"
                >
                    Back to Home
                </Link>
            </div>
        );
    }

    return (
        <div className="min-h-screen bg-white">
            <Head>
                <title>{pageTitle}</title>
                <meta name="description" content={metaDescription} key="description" />
                {canonicalUrl && <link rel="canonical" href={canonicalUrl} key="canonical" />}

                {/* Open Graph / Facebook */}
                <meta property="og:type" content="website" key="og-type" />
                <meta property="og:site_name" content="Highland Events Hub" key="og-site-name" />
                <meta property="og:url" content={canonicalUrl} key="og-url" />
                <meta property="og:title" content={ogTitle} key="og-title" />
                <meta property="og:description" content={collection.subtitle || collection.description || metaDescription} key="og-description" />
                <meta property="og:image" content={ogImage} key="og-image" />
                <meta property="og:image:secure_url" content={ogImage} key="og-image-secure-url" />
                <meta property="og:image:width" content="1200" key="og-image-width" />
                <meta property="og:image:height" content="630" key="og-image-height" />
                <meta property="og:image:alt" content={collection.title} key="og-image-alt" />

                {/* Twitter */}
                <meta name="twitter:card" content="summary_large_image" key="twitter-card" />
                <meta name="twitter:site" content="@HighlandEvents" key="twitter-site" />
                <meta name="twitter:title" content={ogTitle} key="twitter-title" />
                <meta name="twitter:description" content={collection.subtitle || collection.description || metaDescription} key="twitter-description" />
                <meta name="twitter:image" content={ogImage} key="twitter-image" />
            </Head>

            {/* SECTION 1: HERO - ONLY PLACE FOR SHORT DESCRIPTION */}
            <section className="relative min-h-[40vh] flex items-end pb-12 pt-24">
                {/* Background Image Logic Here */}
                {collection.image_url && (
                    <div
                        className="absolute inset-0 bg-cover bg-center"
                        style={{ backgroundImage: `url(${optimizeImage(collection.image_url, 'hero')})` }}
                    />
                )}
                {/* Dark gradient overlay for text legibility */}
                <div className="absolute inset-0 bg-black/40 bg-gradient-to-t from-black/90 via-black/60 to-black/20" />

                <div className="relative z-10 max-w-7xl mx-auto px-4 text-white w-full">
                    {/* Badge */}
                    {(collection as any).badge_text && (
                        <div className="mb-4">
                            <span className="inline-block px-3 py-1 bg-emerald-600 text-white text-xs font-bold tracking-wider rounded-full uppercase shadow-sm">
                                {(collection as any).badge_text}
                            </span>
                        </div>
                    )}

                    {collection.subtitle && (
                        <span className="block mb-2 text-sm font-semibold tracking-wide uppercase text-emerald-400">
                            {collection.subtitle}
                        </span>
                    )}
                    <h1 className="text-4xl md:text-5xl font-bold">{collection.title}</h1>
                    {collection.description && (
                        <p className="text-lg md:text-xl mt-4 max-w-3xl text-gray-100">{collection.description}</p>
                    )}

                    <div className="flex flex-col sm:flex-row sm:items-end sm:justify-between gap-6 mt-8">
                        {/* Stats Bar */}
                        <div className="flex flex-wrap gap-8">
                            {/* Auto Stat: Events */}
                            <div className="flex flex-col">
                                <span className="text-xl md:text-2xl font-bold text-emerald-400">{total}</span>
                                <span className="text-xs md:text-sm text-gray-300 uppercase tracking-wide mt-1">Events</span>
                            </div>
                            
                            {/* Auto Stat: Venues */}
                            <div className="flex flex-col">
                                <span className="text-xl md:text-2xl font-bold text-emerald-400">
                                    {collection.total_venue_count && collection.total_venue_count > 0
                                        ? collection.total_venue_count
                                        : (collection.venues && collection.venues.length > 0
                                            ? collection.venues.length
                                            : new Set(events.map(e => (e as any).venue_id || (e as any).venue?.id).filter(Boolean)).size)}
                                </span>
                                <span className="text-xs md:text-sm text-gray-300 uppercase tracking-wide mt-1">Venues</span>
                            </div>

                            {/* Custom Stat 1 */}
                            {((collection as any).stat_1_label || (collection as any).stat_1_value) && (
                                <div className="flex flex-col">
                                    <span className="text-xl md:text-2xl font-bold text-emerald-400">{(collection as any).stat_1_value}</span>
                                    <span className="text-xs md:text-sm text-gray-300 uppercase tracking-wide mt-1">{(collection as any).stat_1_label}</span>
                                </div>
                            )}
                            {/* Custom Stat 2 */}
                            {((collection as any).stat_2_label || (collection as any).stat_2_value) && (
                                <div className="flex flex-col">
                                    <span className="text-xl md:text-2xl font-bold text-emerald-400">{(collection as any).stat_2_value}</span>
                                    <span className="text-xs md:text-sm text-gray-300 uppercase tracking-wide mt-1">{(collection as any).stat_2_label}</span>
                                </div>
                            )}
                            {/* Custom Stat 3 */}
                            {((collection as any).stat_3_label || (collection as any).stat_3_value) && (
                                <div className="flex flex-col">
                                    <span className="text-xl md:text-2xl font-bold text-emerald-400">{(collection as any).stat_3_value}</span>
                                    <span className="text-xs md:text-sm text-gray-300 uppercase tracking-wide mt-1">{(collection as any).stat_3_label}</span>
                                </div>
                            )}
                        </div>

                        {/* External Link */}
                        {(collection as any).external_link_url && (
                            <div>
                                <a
                                    href={(collection as any).external_link_url}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                    onClick={handleExternalLinkClick}
                                    className="inline-flex items-center px-6 py-3 bg-white text-gray-900 font-semibold rounded-lg hover:bg-gray-100 transition-colors shadow-sm"
                                >
                                    {(collection as any).external_link_label || 'Learn More'}
                                    <svg className="ml-2 w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14" />
                                    </svg>
                                </a>
                            </div>
                        )}
                    </div>
                </div>
            </section>



            {/* SECTION 2: DATE, VENUE & CATEGORY FILTERS */}
            <section className="max-w-7xl mx-auto pt-6 pb-2 px-4 space-y-3">
                {/* Date Filter Pills & Optional Venue Dropdown */}
                <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
                    <div className="min-w-0 flex-1">
                        <DateFilterPills
                            activeFilter={selectedDateFilter}
                            onSelectFilter={(filter) => setSelectedDateFilter(filter)}
                        />
                    </div>

                    {collection?.enable_venue_filter && uniqueVenues.length > 0 && (
                        <div className="shrink-0 flex items-center">
                            <label htmlFor="collection-venue-filter" className="sr-only">Filter by Venue</label>
                            <div className="relative w-full sm:w-auto min-w-[200px]">
                                <select
                                    id="collection-venue-filter"
                                    value={selectedVenue}
                                    onChange={(e) => setSelectedVenue(e.target.value)}
                                    className={`w-full appearance-none rounded-full text-sm font-semibold py-2.5 pl-4 pr-9 transition-all cursor-pointer shadow-xs border ${
                                        selectedVenue !== 'all'
                                            ? 'bg-emerald-50 border-emerald-600 text-emerald-900 ring-1 ring-emerald-600'
                                            : 'bg-white border-gray-200 text-gray-700 hover:border-emerald-500 hover:text-emerald-700'
                                    }`}
                                >
                                    <option value="all">All Venues</option>
                                    {uniqueVenues.map((venueName) => (
                                        <option key={venueName} value={venueName}>
                                            {venueName}
                                        </option>
                                    ))}
                                </select>
                                <div className="pointer-events-none absolute inset-y-0 right-0 flex items-center pr-3.5 text-gray-400">
                                    <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M19 9l-7 7-7-7" />
                                    </svg>
                                </div>
                            </div>
                        </div>
                    )}
                </div>

                {/* Colored Category Filter Pills */}
                <CategoryFilterPills
                    selectedCategoryId={selectedCategoryId}
                    onSelectCategory={(catId) => setSelectedCategoryId(catId)}
                />
            </section>

            {/* SECTION 3: EVENTS LIST */}
            <section className="max-w-7xl mx-auto py-8 px-4">
                <div className="flex items-center justify-between mb-6">
                    <h2 className="text-2xl font-bold text-gray-900">
                        {selectedDateFilter === 'today'
                            ? "Today's Events"
                            : selectedDateFilter === 'weekend' || selectedDateFilter === 'this-weekend'
                            ? "This Weekend's Events"
                            : "All Upcoming Events"}
                        <span className="ml-2.5 text-sm font-normal text-gray-500">
                            ({selectedCategoryId !== null || selectedDateFilter !== 'all' || selectedVenue !== 'all'
                                ? `${displayedEvents.length} shown of ${total}` : total})
                        </span>
                    </h2>

                    {(selectedCategoryId !== null || selectedDateFilter !== 'all' || selectedVenue !== 'all') && (
                        <button
                            type="button"
                            onClick={() => {
                                setSelectedCategoryId(null);
                                setSelectedDateFilter('all');
                                setSelectedVenue('all');
                            }}
                            className="text-xs font-semibold text-emerald-600 hover:text-emerald-700 cursor-pointer"
                        >
                            Reset filters
                        </button>
                    )}
                </div>

                {eventsLoading && !events.length ? (
                    <div className="flex justify-center py-8">
                        <Spinner size="lg" />
                    </div>
                ) : (
                    <>
                        <EventList events={displayedEvents} isLoading={eventsLoading} error={eventsError} dateContext={selectedDateFilter !== 'all' ? eventDateContext({ date: selectedDateFilter === 'this-weekend' ? 'weekend' : selectedDateFilter }) : eventDateContext(dates)} />

                        {/* Infinite Scroll Sentinel */}
                        {hasMore && !eventsLoading && !eventsError && (
                            <div ref={loadMoreRef} className="mt-8 flex justify-center py-4">
                                {isLoadingMore && (
                                    <div className="flex items-center gap-2 text-gray-500">
                                        <svg className="animate-spin h-5 w-5" fill="none" viewBox="0 0 24 24">
                                            <circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" />
                                            <path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z" />
                                        </svg>
                                        <span>Loading more events...</span>
                                    </div>
                                )}
                            </div>
                        )}
                    </>
                )}
            </section>
        </div>
    );
}

export const getServerSideProps: GetServerSideProps<CollectionPageProps> = async (context) => {
    const { slug } = context.params as { slug: string };

    try {
        const collection = await getCollectionBySlug(slug);
        if (!collection || !collection.is_active) {
            return { notFound: true };
        }

        const siteUrl = (process.env.NEXT_PUBLIC_BASE_URL || 'https://highlandeventshub.co.uk').replace(/\/$/, '');
        const canonicalUrl = `${siteUrl}/collections/${collection.slug || slug}`;
        const ogTitle = collection.seo_title || collection.title;
        const pageTitle = `${ogTitle} | Highland Events Hub`;
        const metaDescription = (
            collection.seo_description ||
            collection.subtitle ||
            collection.meta_description ||
            collection.description ||
            'Curated collection of events across the Scottish Highlands on Highland Events Hub.'
        ).trim();

        const ogImage = resolveCollectionOgImage(collection, siteUrl);

        return {
            props: {
                initialCollection: collection,
                meta: {
                    title: pageTitle,
                    description: metaDescription,
                    url: canonicalUrl,
                    image: ogImage,
                    type: 'website',
                },
            },
        };
    } catch (error) {
        console.error('SSR Error fetching collection:', error);
        return { notFound: true };
    }
};

