import { useEffect, useState } from "react";
import {
  Plane,
  MapPin,
  CalendarDays,
  Wallet,
  Users,
  Sparkles,
  Compass,
  Mountain,
  LoaderCircle,
  Clock,
  IndianRupee,
  ArrowUpRight,
  Check,
  ChevronDown,
  Globe2,
  Heart,
  ShieldCheck,
  AlertCircle,
  Sunrise,
  Download,
  Route,
  Footprints,
  ExternalLink,
  Navigation,
  ArrowRight,
} from "lucide-react";
import "./App.css";
import ItineraryMap from "./ItineraryMap";

const API_URL = import.meta.env.VITE_API_URL || "http://127.0.0.1:8000";

const interestOptions = [
  { name: "Nature", emoji: "🌿" },
  { name: "Adventure", emoji: "🧗" },
  { name: "History", emoji: "🏛️" },
  { name: "Food", emoji: "🍜" },
  { name: "Beaches", emoji: "🏖️" },
  { name: "Shopping", emoji: "🛍️" },
  { name: "Culture", emoji: "🎭" },
  { name: "Photography", emoji: "📸" },
];

function toAmount(value, fallback = 0) {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string") {
    const cleaned = value.replace(/[₹,\s]/g, "");
    const parsed = Number(cleaned);
    if (cleaned !== "" && Number.isFinite(parsed)) return parsed;
  }
  return fallback;
}

function formatRupees(value, fallback = 0) {
  return toAmount(value, fallback).toLocaleString("en-IN", {
    maximumFractionDigits: 0,
  });
}


function getCostValue(costs, ...keys) {
  if (!costs || typeof costs !== "object") return 0;
  for (const key of keys) {
    if (costs[key] !== undefined && costs[key] !== null) return toAmount(costs[key], 0);
  }
  return 0;
}

function formatCost(value) {
  return `₹${formatRupees(value)}`;
}

function getBudgetSummary(trip) {
  const summary = trip?.budget_summary || {};
  const budget = toAmount(summary.provided_budget, toAmount(trip?.budget, 0));
  const estimatedTotal = getCostValue(summary, "estimated_total_cost", "estimated_total");
  const remaining = getCostValue(summary, "remaining_budget");
  const overBudget = getCostValue(summary, "over_budget_amount");
  return {
    budget, estimatedTotal, remaining, overBudget,
    withinBudget: typeof summary.within_budget === "boolean" ? summary.within_budget : estimatedTotal <= budget,
    scope: summary.cost_scope || "Estimated activity fees, food and local transport. Accommodation and intercity travel may be excluded.",
    note: summary.pricing_note || "These are illustrative estimates. Actual prices may vary.",
  };
}

function getErrorMessage(data) {
  const detail = data?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        const field = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : "input";
        const message = item.msg || "Please check this value.";
        return `${String(field).replaceAll("_", " ")}: ${message}`;
      })
      .join(" ");
  }
  // FastAPI may return validation messages in a separate `errors` array.
  if (Array.isArray(data?.errors)) {
    return data.errors
      .map((item) => {
        const field = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : "input";
        const message = item.msg || "Please check this value.";
        return `${String(field).replaceAll("_", " ")}: ${message}`;
      })
      .join(" ");
  }
  return "We couldn't complete the request. Please check your details and try again.";
}

const PAGE_PATHS = {
  discover: "/discover",
  planner: "/planner",
  itinerary: "/itinerary",
  trips: "/trips",
};

function getPageFromPath(pathname = window.location.pathname) {
  const normalizedPath = pathname.replace(/\/+$/, "") || "/";
  const matchingPage = Object.entries(PAGE_PATHS).find(([, path]) => path === normalizedPath);
  return matchingPage?.[0] || "discover";
}

function App() {
  const [currentPage, setCurrentPage] = useState(() => getPageFromPath());

  // Keep the visible page in sync with the browser URL and Back/Forward buttons.
  useEffect(() => {
    const handlePopState = () => {
      setCurrentPage(getPageFromPath());
      window.scrollTo({ top: 0, behavior: "auto" });
    };
    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, []);

  const navigateToPage = (page) => {
    const safePage = Object.hasOwn(PAGE_PATHS, page) ? page : "discover";
    const nextPath = PAGE_PATHS[safePage];
    if (window.location.pathname !== nextPath) {
      window.history.pushState({ page: safePage }, "", nextPath);
    }
    setCurrentPage(safePage);
    window.scrollTo({ top: 0, behavior: "auto" });
  };

  const [destination, setDestination] = useState("");
  const [destinationDirectory, setDestinationDirectory] = useState([]);
  const [destinationSuggestionsOpen, setDestinationSuggestionsOpen] =
    useState(false);

  const [startDate, setStartDate] = useState("");
  const [days, setDays] = useState("3");
  const [budget, setBudget] = useState("15000");
  const [travelers, setTravelers] = useState("2");
  const [interests, setInterests] = useState(["Nature", "Food"]);
  const [itinerary, setItinerary] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  const [savedTrips, setSavedTrips] = useState([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [savingTrip, setSavingTrip] = useState(false);
  const [historyMessage, setHistoryMessage] = useState("");
  const [historyError, setHistoryError] = useState("");
  const [activeSavedTripId, setActiveSavedTripId] = useState(null);

  const [authToken, setAuthToken] = useState(
    () => sessionStorage.getItem("voyageai_token") || ""
  );
  const [authUser, setAuthUser] = useState(() => {
    try {
      return JSON.parse(sessionStorage.getItem("voyageai_user") || "null");
    } catch {
      return null;
    }
  });
  const [authMode, setAuthMode] = useState("login");
  const [authEmail, setAuthEmail] = useState("");
  const [authPassword, setAuthPassword] = useState("");
  const [authLoading, setAuthLoading] = useState(false);
  const [authMessage, setAuthMessage] = useState("");
  const [authError, setAuthError] = useState("");


  useEffect(() => {
    let cancelled = false;

    async function loadDestinationDirectory() {
      try {
        const response = await fetch(`${API_URL}/api/destinations`);
        if (!response.ok) return;

        const data = await response.json();
        if (!cancelled && Array.isArray(data.directory)) {
          setDestinationDirectory(data.directory);
        }
      } catch {
        // Keep manual destination entry available if the API is unavailable.
      }
    }

    loadDestinationDirectory();

    return () => {
      cancelled = true;
    };
  }, []);

  const filteredDestinationSuggestions = (() => {
    const query = destination.trim().toLocaleLowerCase();

    if (query.length < 2) return [];

    return destinationDirectory
      .filter((item) => {
        const name = String(item.name || "").toLocaleLowerCase();
        const unit = String(item.state_or_ut || "").toLocaleLowerCase();
        const type = String(item.type || "").toLocaleLowerCase();

        return (
          name.includes(query) ||
          unit.includes(query) ||
          type.includes(query)
        );
      })
      .slice(0, 8);
  })();

  const today = new Date();
  const minDate = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;

  function toggleInterest(interest) {
    setInterests((current) =>
      current.includes(interest)
        ? current.filter((item) => item !== interest)
        : [...current, interest]
    );
  }

  async function generateTrip(event) {
    event.preventDefault();
    setError("");

    const cleanDestination = destination.trim();
    const numericBudget = Number(budget);
    const numericDays = Number(days);
    const numericTravelers = Number(travelers);

    if (cleanDestination.length < 2) {
      setError("Enter a destination with at least 2 characters.");
      return;
    }
    if (!startDate) {
      setError("Choose the date you'd like to begin your adventure.");
      return;
    }
    if (startDate < minDate) {
      setError("Your start date can't be in the past. Please choose today or a future date.");
      return;
    }
    if (!Number.isFinite(numericBudget) || numericBudget <= 0 || numericBudget > 100000000) {
      setError("Enter a budget greater than ₹0 and no more than ₹10,00,00,000.");
      return;
    }
    if (!Number.isInteger(numericDays) || numericDays < 1 || numericDays > 14) {
      setError("Choose a trip duration between 1 and 14 days.");
      return;
    }
    if (!Number.isInteger(numericTravelers) || numericTravelers < 1 || numericTravelers > 100) {
      setError("Enter a traveler count between 1 and 100.");
      return;
    }

    setLoading(true);
    setItinerary(null);

    try {
      const response = await fetch(`${API_URL}/api/trips/preview`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          destination: cleanDestination,
          start_date: startDate,
          days: numericDays,
          budget: numericBudget,
          travelers: numericTravelers,
          interests,
        }),
      });

      let data;
      try {
        data = await response.json();
      } catch {
        throw new Error("The server returned an unreadable response. Please try again.");
      }

      if (!response.ok) throw new Error(getErrorMessage(data));
      setItinerary(data);
      navigateToPage("itinerary");
    } catch (err) {
      setError(
        err instanceof TypeError
          ? "We couldn't reach VoyageAI's server. Check that the backend is running and try again."
          : err.message || "Something went wrong. Please try again."
      );
    } finally {
      setLoading(false);
    }
  }



  function clearSession(message = "Your session has expired. Please sign in again.") {
    sessionStorage.removeItem("voyageai_token");
    sessionStorage.removeItem("voyageai_user");
    setAuthToken("");
    setAuthUser(null);
    setSavedTrips([]);
    setActiveSavedTripId(null);
    setHistoryMessage("");
    setHistoryError(message);
  }

  async function handleAuthSubmit(event) {
    event.preventDefault();
    setAuthError("");
    setAuthMessage("");

    const email = authEmail.trim().toLowerCase();

    if (!email || !authPassword) {
      setAuthError("Enter your email address and password.");
      return;
    }

    if (authMode === "register" && authPassword.length < 12) {
      setAuthError("Your password must contain at least 12 characters.");
      return;
    }

    setAuthLoading(true);

    try {
      const endpoint = authMode === "register" ? "register" : "login";
      const response = await fetch(`${API_URL}/api/auth/${endpoint}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password: authPassword }),
      });

      const data = await response.json();

      if (!response.ok) {
        throw new Error(getErrorMessage(data));
      }

      if (!data.access_token || !data.user) {
        throw new Error("The server response was incomplete. Please try again.");
      }

      sessionStorage.setItem("voyageai_token", data.access_token);
      sessionStorage.setItem("voyageai_user", JSON.stringify(data.user));

      setAuthToken(data.access_token);
      setAuthUser(data.user);
      setAuthPassword("");
      setSavedTrips([]);
      setAuthMessage(data.message || "You are signed in successfully.");
      setHistoryError("");
      setHistoryMessage("");

    } catch (err) {
      setAuthError(
        err instanceof TypeError
          ? "Could not reach the backend. Check that the server is running."
          : err.message || "Authentication failed. Please try again."
      );
    } finally {
      setAuthLoading(false);
    }
  }

  function logout() {
    clearSession("");
    setAuthMessage("");
    setAuthError("");
    setAuthPassword("");
    setHistoryError("");
    setHistoryMessage("You have signed out.");
  }

  async function loadSavedTrips() {
    if (!authToken) {
      setSavedTrips([]);
      setHistoryLoading(false);
      return;
    }
    setHistoryLoading(true);
    setHistoryError("");
    try {
      const response = await fetch(`${API_URL}/api/trips`, {
        headers: { Authorization: `Bearer ${authToken}` },
      });
      const data = await response.json();

      if (response.status === 401 || response.status === 403) {
        clearSession();
        return;
      }
      if (!response.ok) throw new Error(getErrorMessage(data));
      setSavedTrips(data.trips || []);
    } catch (err) {
      setHistoryError(err instanceof TypeError
        ? "Could not reach the backend. Check that the server is running."
        : err.message || "Could not load saved trips.");
    } finally {
      setHistoryLoading(false);
    }
  }

  useEffect(() => {
    if (authToken) {
      loadSavedTrips();
    } else {
      setSavedTrips([]);
      setHistoryLoading(false);
    }
  }, [authToken]);

 
async function saveCurrentTrip() {
  if (!itinerary) return;

  if (!authToken || !authUser) {
    setHistoryMessage("");
    setHistoryError("Please sign in to your VoyageAI account before saving this trip.");
    return;
  }

  setSavingTrip(true);
  setHistoryMessage("");
  setHistoryError("");

  try {
    const response = await fetch(`${API_URL}/api/trips/save`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${authToken}`,
      },
      body: JSON.stringify({
        destination: destination.trim(),
        start_date: startDate,
        days: Number(days),
        budget: Number(budget),
        travelers: Number(travelers),
        interests,
      }),
    });

    const data = await response.json();

    // Clear an invalid or expired session, just like other protected actions.
    if (response.status === 401 || response.status === 403) {
      clearSession();
      return;
    }

    if (!response.ok) {
      throw new Error(getErrorMessage(data));
    }

    setItinerary(data.trip);
    setActiveSavedTripId(data.id);
    setHistoryMessage(
      `Trip to ${data.trip.destination} saved successfully.`
    );

    await loadSavedTrips();
  } catch (err) {
    setHistoryError(
      err instanceof TypeError
        ? "Could not reach the backend. Check that the server is running."
        : err.message || "Could not save this trip."
    );
  } finally {
    setSavingTrip(false);
  }
}


  async function openSavedTrip(tripId) {
    setHistoryError("");
    setHistoryMessage("");
    try {
      const response = await fetch(`${API_URL}/api/trips/${tripId}`, {
        headers: { Authorization: `Bearer ${authToken}` },
      });
      const data = await response.json();

      if (response.status === 401 || response.status === 403) {
        clearSession();
        return;
      }
      if (!response.ok) throw new Error(getErrorMessage(data));
      const trip = data.trip;
      setItinerary(trip);
      setActiveSavedTripId(data.id);
      setDestination(trip.destination || "");
      setStartDate(trip.start_date || "");
      setDays(String(trip.days || 3));
      setBudget(String(trip.budget || 15000));
      setTravelers(String(trip.travelers || 2));
      setInterests(trip.interests || []);
      navigateToPage("itinerary");
    } catch (err) {
      setHistoryError(err instanceof TypeError
        ? "Could not reach the backend. Check that the server is running."
        : err.message || "Could not open this saved trip.");
    }
  }

  async function deleteSavedTrip(tripId) {
    if (!window.confirm("Delete this saved trip? This action cannot be undone.")) return;
    setHistoryError("");
    setHistoryMessage("");
    try {
      const response = await fetch(`${API_URL}/api/trips/${tripId}`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${authToken}` },
      });
      const data = await response.json();

      if (response.status === 401 || response.status === 403) {
        clearSession();
        return;
      }
      if (!response.ok) throw new Error(getErrorMessage(data));
      setSavedTrips(current => current.filter(trip => trip.id !== tripId));
      if (activeSavedTripId === tripId) setActiveSavedTripId(null);
      setHistoryMessage("Saved trip deleted.");
    } catch (err) {
      setHistoryError(err instanceof TypeError
        ? "Could not reach the backend. Check that the server is running."
        : err.message || "Could not delete this trip.");
    }
  }

  function downloadItinerary() {
    if (!itinerary) return;
    const lines = [
      `VoyageAI itinerary: ${itinerary.destination}`,
      `${itinerary.days} days | ${itinerary.travelers} travelers | Budget ₹${formatRupees(itinerary.budget)}`,
      `Start date: ${itinerary.start_date}`,
      "",
      ...itinerary.itinerary.flatMap((day) => [
        `DAY ${day.day} — ${day.date} — ${day.region || "Explore"}`,
        ...(day.activities || []).map((activity) => `  ${activity.time}  ${activity.title} (${activity.location})`),
        "",
      ]),
      itinerary.notice || "",
    ];
    const blob = new Blob([lines.join("\n")], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `VoyageAI-${String(itinerary.destination).replace(/[^a-z0-9]+/gi, "-")}-itinerary.txt`;
    link.click();
    URL.revokeObjectURL(url);
  }

  return (
    <div className={`app-shell page-${currentPage}`} id="home">
      <header className="navbar">
        <button type="button" onClick={() => navigateToPage("discover")} className="brand brand-button" aria-label="VoyageAI home">
          <span className="brand-mark"><Plane size={20} fill="currentColor" /></span>
          <span>Voyage<span className="brand-ai">AI</span></span>
        </button>

        <nav className="nav-links" aria-label="Main navigation">
          <button type="button" className={currentPage === "discover" ? "nav-current" : ""} aria-current={currentPage === "discover" ? "page" : undefined} onClick={() => navigateToPage("discover")}>Discover</button>
          <button type="button" className={currentPage === "planner" ? "nav-current" : ""} aria-current={currentPage === "planner" ? "page" : undefined} onClick={() => navigateToPage("planner")}>Trip planner</button>
          <button type="button" className={currentPage === "itinerary" ? "nav-current" : ""} aria-current={currentPage === "itinerary" ? "page" : undefined} onClick={() => navigateToPage("itinerary")}>My itinerary</button>
          <button type="button" className={currentPage === "trips" ? "nav-current" : ""} aria-current={currentPage === "trips" ? "page" : undefined} onClick={() => { navigateToPage("trips"); if (authToken) loadSavedTrips(); }}>My Trips</button>
        </nav>

        <button type="button" className="nav-cta" onClick={() => navigateToPage("planner")}>Plan your trip <ArrowUpRight size={16} /></button>
      </header>

      <main>
        <section className={`auth-panel ${currentPage !== "trips" ? "page-hidden" : ""}`} aria-label="VoyageAI account">
          {authUser ? (
            <div style={{
              display: "flex",
              flexWrap: "wrap",
              alignItems: "center",
              justifyContent: "space-between",
              gap: "12px",
            }}>
              <div>
                <strong>Welcome back!</strong>
                <p style={{ margin: "6px 0 0" }}>
                  Signed in as {authUser.email}
                </p>
                {authMessage && <p role="status">{authMessage}</p>}
              </div>
              <button type="button" className="download-button" onClick={logout}>
                Sign out
              </button>
            </div>
          ) : (
            <div>
              <span className="eyebrow">YOUR PERSONAL TRAVEL COLLECTION</span>
              <h2 style={{ margin: "8px 0" }}>
                {authMode === "login" ? "Sign in to VoyageAI" : "Create your account"}
              </h2>
              <p>Sign in to save, reopen, and manage your own travel itineraries.</p>

              <form
                onSubmit={handleAuthSubmit}
                style={{
                  display: "grid",
                  gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))",
                  gap: "12px",
                  alignItems: "end",
                  marginTop: "16px",
                }}
              >
                <label className="field">
                  <span className="field-label">Email address</span>
                  <input
                    type="email"
                    autoComplete="email"
                    required
                    maxLength={254}
                    value={authEmail}
                    onChange={(event) => setAuthEmail(event.target.value)}
                    placeholder="you@example.com"
                  />
                </label>

                <label className="field">
                  <span className="field-label">Password</span>
                  <input
                    type="password"
                    autoComplete={authMode === "login" ? "current-password" : "new-password"}
                    required
                    minLength={authMode === "register" ? 12 : 1}
                    maxLength={128}
                    value={authPassword}
                    onChange={(event) => setAuthPassword(event.target.value)}
                    placeholder={authMode === "register" ? "At least 12 characters" : "Your password"}
                  />
                </label>

                <button
                  type="submit"
                  className="generate-button"
                  disabled={authLoading}
                >
                  {authLoading
                    ? "Please wait..."
                    : authMode === "login" ? "Sign in" : "Create account"}
                </button>
              </form>

              <div style={{ marginTop: "12px" }}>
                {authMode === "login"
                  ? "New to VoyageAI? "
                  : "Already have an account? "}
                <button
                  type="button"
                  className="history-refresh-link"
                  onClick={() => {
                    setAuthMode(authMode === "login" ? "register" : "login");
                    setAuthError("");
                    setAuthMessage("");
                  }}
                >
                  {authMode === "login" ? "Create an account" : "Sign in instead"}
                </button>
              </div>

              {authError && (
                <div className="error-message" role="alert" style={{ marginTop: "12px" }}>
                  <AlertCircle size={18} /><span>{authError}</span>
                </div>
              )}
              {authMessage && (
                <p role="status" style={{ marginTop: "12px" }}>{authMessage}</p>
              )}
              <p style={{ fontSize: "13px", marginTop: "12px" }}>
                You can still create and export a trip without signing in.
                Your saved trips require an account.
              </p>
            </div>
          )}
        </section>

        <section className={`discover-hero ${currentPage !== "discover" ? "page-hidden" : ""}`} aria-labelledby="discover-title">
          <div className="discover-hero-copy">
            <div className="eyebrow"><span className="eyebrow-line" /> MADE FOR THE CURIOUS</div>
            <h1 id="discover-title">India is not one place.<br /><em>It is a thousand feelings.</em></h1>
            <p className="discover-lede">
              Follow misty mountain trails, taste the stories behind regional food, and wander through centuries of living heritage. Find the India that feels like yours.
            </p>
            <div className="discover-search" role="search">
              <MapPin size={19} aria-hidden="true" />
              <label className="sr-only" htmlFor="discover-destination">Where would you like to go?</label>
              <input
                id="discover-destination"
                type="text"
                value={destination}
                onChange={(event) => setDestination(event.target.value)}
                onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); navigateToPage("planner"); } }}
                placeholder="Where would you like to go?"
                maxLength={100}
              />
              <button type="button" className="discover-search-button" onClick={() => navigateToPage("planner")} aria-label="Start planning your trip">Start exploring <ArrowUpRight size={17} /></button>
            </div>
            <div className="discover-trust-row">
              <span><Compass size={16} /> Built around your interests</span>
              <span><Route size={16} /> Thoughtful day-by-day routes</span>
            </div>
          </div>
          <div className="discover-visual" aria-label="A glimpse of India's natural and cultural beauty">
            <div className="discover-photo discover-photo-main">
              <img src="https://images.unsplash.com/photo-1524492412937-b28074a5d7da?auto=format&fit=crop&w=1200&q=85" alt="The Taj Mahal, a celebrated landmark of Indian heritage" />
              <div className="discover-photo-caption"><span>TIMELESS HERITAGE</span><strong>Stories carved in stone</strong></div>
            </div>
            <div className="discover-photo discover-photo-nature">
              <img src="https://images.unsplash.com/photo-1511497584788-876760111969?auto=format&fit=crop&w=700&q=85" alt="Sunlight passing through a lush green forest" loading="lazy" />
              <span className="discover-photo-label"><Mountain size={14} /> Find your wild</span>
            </div>
            <div className="discover-stamp"><span>THE</span><strong>INDIAN<br />JOURNEY</strong><span>STARTS HERE</span><Globe2 size={18} /></div>
          </div>
        </section>

        <section className={`india-themes ${currentPage !== "discover" ? "page-hidden" : ""}`} aria-labelledby="india-themes-title">
          <div className="themes-heading">
            <div>
              <span className="eyebrow"><span className="eyebrow-line" /> FIND YOUR KIND OF INDIA</span>
              <h2 id="india-themes-title">Many worlds. <em>One journey.</em></h2>
            </div>
            <p>Choose what inspires you. Your itinerary will be built from the destination information available to VoyageAI.</p>
          </div>
          <div className="theme-grid">
            <button type="button" className="theme-card theme-nature" onClick={() => { setInterests(["Nature"]); navigateToPage("planner"); }} aria-label="Plan a nature-focused trip">
              <img src="https://images.unsplash.com/photo-1511497584788-876760111969?auto=format&fit=crop&w=900&q=85" alt="Sunlight filtering through a lush green forest" loading="lazy" />
              <span className="theme-card-shade" />
              <span className="theme-card-content"><span className="theme-index">01 / THE OUTDOORS</span><strong>Into the wild</strong><small>Mountains, forests, waterfalls & coastlines</small><span className="theme-card-link">Explore nature <ArrowUpRight size={16} /></span></span>
            </button>
            <button type="button" className="theme-card theme-culture" onClick={() => { setInterests(["Culture"]); navigateToPage("planner"); }} aria-label="Plan a culture-focused trip">
              <img src="https://images.unsplash.com/photo-1590736969955-71cc94901144?auto=format&fit=crop&w=900&q=85" alt="Colourful traditional Indian cultural details" loading="lazy" onError={(event) => { event.currentTarget.style.display = "none"; }} />
              <span className="theme-card-shade" />
              <span className="theme-card-content"><span className="theme-index">02 / LIVING TRADITIONS</span><strong>Feel the culture</strong><small>Food, festivals, crafts & local life</small><span className="theme-card-link">Discover culture <ArrowUpRight size={16} /></span></span>
            </button>
            <button type="button" className="theme-card theme-heritage" onClick={() => { setInterests(["History"]); navigateToPage("planner"); }} aria-label="Plan a heritage-focused trip">
              <img src="https://images.unsplash.com/photo-1524492412937-b28074a5d7da?auto=format&fit=crop&w=900&q=85" alt="Taj Mahal, a historic Indian monument" loading="lazy" />
              <span className="theme-card-shade" />
              <span className="theme-card-content"><span className="theme-index">03 / TIMELESS STORIES</span><strong>Walk through history</strong><small>Forts, palaces, temples & old cities</small><span className="theme-card-link">Explore heritage <ArrowUpRight size={16} /></span></span>
            </button>
          </div>
        </section>

        <section className={`how-section ${currentPage !== "discover" ? "page-hidden" : ""}`} id="how-it-works">
          <div className="how-heading"><span className="eyebrow">YOUR JOURNEY, THOUGHTFULLY PLANNED</span><h2>From daydream to <em>departure.</em></h2></div>
          <div className="steps-grid">
            <article className="step-card"><span className="step-count">01</span><span className="step-icon"><Compass size={21} /></span><h3>Pick your place</h3><p>Choose a destination, date and the people coming along.</p></article>
            <article className="step-card"><span className="step-count">02</span><span className="step-icon"><Wallet size={21} /></span><h3>Set your pace</h3><p>Tell us your budget and the experiences you love most.</p></article>
            <article className="step-card"><span className="step-count">03</span><span className="step-icon"><Sparkles size={21} /></span><h3>Get your plan</h3><p>Explore a day-by-day itinerary tailored to your choices.</p></article>
          </div>
        </section>

        <section className={`planner-section ${currentPage !== "planner" ? "page-hidden" : ""}`} id="planner">
          <div className="planner-intro">
            <span className="eyebrow"><span className="eyebrow-line" /> LET’S MAKE IT PERSONAL</span>
            <h2>Your next adventure<br /><em>starts with you.</em></h2>
            <p>A few details are all we need. You bring the dream; we’ll help shape the journey.</p>
            <div className="planner-promise"><ShieldCheck size={18} /><span>Your preferences stay focused on planning your trip.</span></div>
          </div>

          <form className="planner-card" onSubmit={generateTrip} noValidate>
            <div className="form-heading"><div><span className="form-kicker">YOUR JOURNEY</span><h3>Let’s plan something great.</h3></div><span className="form-step"><Sparkles size={14} /> STEP 01</span></div>

            <div className="form-grid">
              <div className="field field-wide destination-field">
                <label className="field-label" htmlFor="destination-input">
                  <MapPin size={16} /> Destination
                </label>
                <input
                  id="destination-input"
                  type="text"
                  placeholder="Search states, cities, or destinations..."
                  value={destination}
                  onChange={(event) => {
                    setDestination(event.target.value);
                    setDestinationSuggestionsOpen(true);
                  }}
                  onFocus={() => setDestinationSuggestionsOpen(true)}
                  onBlur={() => {
                    window.setTimeout(
                      () => setDestinationSuggestionsOpen(false),
                      150
                    );
                  }}
                  onKeyDown={(event) => {
                    if (event.key === "Escape") {
                      setDestinationSuggestionsOpen(false);
                    }
                  }}
                  minLength={2}
                  maxLength={100}
                  autoComplete="off"
                  role="combobox"
                  aria-autocomplete="list"
                  aria-expanded={
                    destinationSuggestionsOpen &&
                    filteredDestinationSuggestions.length > 0
                  }
                  aria-controls="destination-suggestions"
                  aria-describedby={error ? "form-error" : undefined}
                />

                {destinationSuggestionsOpen &&
                  destination.trim().length >= 2 &&
                  filteredDestinationSuggestions.length > 0 && (
                    <div
                      className="destination-suggestions"
                      id="destination-suggestions"
                      role="listbox"
                      aria-label="Destination suggestions"
                    >
                      {filteredDestinationSuggestions.map((item) => (
                        <button
                          className="destination-suggestion"
                          key={`${item.name}-${item.state_or_ut}-${item.type}`}
                          type="button"
                          role="option"
                          aria-selected={destination === item.name}
                          onMouseDown={(event) => event.preventDefault()}
                          onClick={() => {
                            setDestination(item.name);
                            setDestinationSuggestionsOpen(false);
                          }}
                        >
                          <span className="destination-suggestion-icon">
                            <MapPin size={16} />
                          </span>
                          <span className="destination-suggestion-copy">
                            <strong>{item.name}</strong>
                            <small>
                              {item.type === "Destination"
                                ? `Destination · ${item.state_or_ut}`
                                : item.type === "Capital"
                                  ? `Capital · ${item.state_or_ut}`
                                  : item.type}
                            </small>
                          </span>
                          <ArrowUpRight
                            className="destination-suggestion-arrow"
                            size={15}
                          />
                        </button>
                      ))}
                    </div>
                  )}

                <span className="destination-help">
                  Search Indian states, Union Territories, capitals, and cities,
                  or enter any destination yourself.
                </span>
              </div>
              <label className="field">
                <span className="field-label"><CalendarDays size={16} /> Start date</span>
                <input type="date" value={startDate} min={minDate} onChange={(event) => setStartDate(event.target.value)} />
              </label>
              <label className="field">
                <span className="field-label"><Clock size={16} /> Trip duration</span>
                <span className="select-wrap"><select value={days} onChange={(event) => setDays(event.target.value)}>{[1, 2, 3, 4, 5, 7, 10, 14].map((day) => <option key={day} value={day}>{day} {day === 1 ? "day" : "days"}</option>)}</select><ChevronDown size={16} /></span>
              </label>
              <label className="field">
                <span className="field-label"><Wallet size={16} /> Total budget <span className="field-unit">INR ₹</span></span>
                <input type="number" min="1" max="100000000" step="1" placeholder="15000" value={budget} onChange={(event) => setBudget(event.target.value)} />
              </label>
              <label className="field">
                <span className="field-label"><Users size={16} /> Travelers</span>
                <span className="select-wrap"><select value={travelers} onChange={(event) => setTravelers(event.target.value)}>{[1, 2, 3, 4, 5, 6, 7, 8, 10].map((number) => <option key={number} value={number}>{number} {number === 1 ? "traveler" : "travelers"}</option>)}</select><ChevronDown size={16} /></span>
              </label>
            </div>

            <div className="interests-area">
              <div className="interest-heading"><span className="field-label"><Sparkles size={16} /> What are you into?</span><span className="optional-label">CHOOSE ANY</span></div>
              <p>Choose the things that make a trip memorable for you.</p>
              <div className="interest-list">
                {interestOptions.map((interest) => {
                  const selected = interests.includes(interest.name);
                  return <button type="button" key={interest.name} className={`interest-chip ${selected ? "selected" : ""}`} onClick={() => toggleInterest(interest.name)} aria-pressed={selected}><span className="interest-emoji">{interest.emoji}</span>{interest.name}{selected && <Check size={14} className="interest-check" />}</button>;
                })}
              </div>
            </div>

            {error && <div className="error-message" id="form-error" role="alert"><AlertCircle size={18} /><span>{error}</span></div>}

            <button type="submit" className="generate-button" disabled={loading}>
              {loading ? <><LoaderCircle className="spinner" size={19} /> Creating your itinerary…</> : <>Create my travel plan <ArrowUpRight size={19} /></>}
            </button>
            <p className="form-footnote"><ShieldCheck size={14} /> No booking required. Just inspiration for your next trip.</p>
          </form>
        </section>

        {itinerary && <section className={`results-section ${currentPage !== "itinerary" ? "page-hidden" : ""}`} id="results">
          <div className="results-header"><div><span className="eyebrow"><span className="eyebrow-line" /> YOUR PERSONALIZED ITINERARY</span><h2>Welcome to <em>{itinerary.destination}.</em></h2><p className="results-subtitle">A little more exploring. A lot more remembering.</p></div><div className="results-actions">
            <button className="save-trip-button" type="button" onClick={saveCurrentTrip} disabled={savingTrip}>
              {savingTrip ? <><LoaderCircle className="spinner" size={17} /> Saving...</> : <><Check size={17} /> Save trip</>}
            </button>
            <button className="download-button" type="button" onClick={downloadItinerary}><Download size={17} /> Export plan</button>
          </div></div>

          {historyMessage && <div className="history-success" role="status"><Check size={17} /><span>{historyMessage}</span></div>}
          {historyError && <div className="error-message" role="alert"><AlertCircle size={18} /><span>{historyError}</span></div>}

          <div className="trip-overview">
            <div className="overview-destination"><span className="overview-icon"><MapPin size={20} /></span><div><small>DESTINATION</small><strong>{itinerary.destination}</strong></div></div>
            <div className="overview-item"><CalendarDays size={18} /><div><small>START DATE</small><strong>{itinerary.start_date}</strong></div></div>
            <div className="overview-item"><Clock size={18} /><div><small>DURATION</small><strong>{itinerary.days} days</strong></div></div>
            <div className="overview-item"><Users size={18} /><div><small>TRAVELERS</small><strong>{itinerary.travelers}</strong></div></div>
            <div className="overview-item"><IndianRupee size={18} /><div><small>TOTAL BUDGET</small><strong>₹{formatRupees(itinerary.budget)}</strong></div></div>
          </div>

          <div className="daily-budget-note"><Wallet size={17} /><span>Approximate daily budget</span><strong>₹{formatRupees(itinerary.estimated_daily_budget, toAmount(itinerary.budget) / Math.max(1, toAmount(itinerary.days, 1)))}</strong><small>Actual costs may vary.</small></div>
          {(() => {
            const summary = getBudgetSummary(itinerary);
            return <section className="budget-summary" aria-label="Trip budget estimate">
              <div className="budget-summary-heading">
                <span className="budget-summary-icon"><Wallet size={19} /></span>
                <div><span className="step-label">TRIP COST ESTIMATE</span><h3>Know where your budget goes.</h3></div>
                <span className={`budget-status ${summary.withinBudget ? "within" : "over"}`}>{summary.withinBudget ? "Within budget" : "Over budget"}</span>
              </div>
              <div className="budget-metrics">
                <div className="budget-metric"><span>Your budget</span><strong>{formatCost(summary.budget)}</strong></div>
                <div className="budget-metric"><span>Estimated trip cost</span><strong>{formatCost(summary.estimatedTotal)}</strong></div>
                <div className={`budget-metric ${summary.withinBudget ? "metric-positive" : "metric-warning"}`}><span>{summary.withinBudget ? "Estimated remaining" : "Estimated over budget"}</span><strong>{formatCost(summary.withinBudget ? summary.remaining : summary.overBudget)}</strong></div>
              </div>
              {!summary.withinBudget && <p className="budget-warning"><AlertCircle size={15} /> Estimated costs exceed your budget. Consider reducing activities or adjusting your budget.</p>}
              <p className="cost-scope"><strong>What this estimate covers:</strong> {summary.scope}</p>
              <p className="cost-disclaimer">{summary.note}</p>
            </section>;
          })()}


          <ItineraryMap itinerary={itinerary} />
          <div className="itinerary-list">
            {(itinerary.itinerary || []).map((day) => <article className="day-card" key={day.day}>
              <div className="day-heading"><span className="day-number">{String(day.day).padStart(2, "0")}</span><div className="day-title-wrap"><span className="step-label">DAY {day.day}</span><h3>{day.region || `Day ${day.day} discoveries`}</h3><p><CalendarDays size={14} /> {day.date}</p></div><span className="day-tag"><Sunrise size={14} /> Explore</span></div>
              <div className="activities">{(day.activities || []).map((activity, index) => <div className="activity" key={`${day.day}-${activity.title}-${index}`}><div className="activity-timeline"><span className="activity-dot" />{index < (day.activities || []).length - 1 && <span className="timeline-line" />}</div><span className="activity-time">{activity.time}</span><div className="activity-info"><strong>{activity.title}</strong><span><MapPin size={13} /> {activity.location || day.region || itinerary.destination}</span></div><div className="activity-meta"><span className="activity-category">{activity.category || "Explore"}</span><span className={`activity-verification ${activity.verification_status === "needs_review_attraction_identity_and_exact_location_not_verified" ? "needs-review" : activity.verification_status === "government_source_found_access_not_verified" ? "source-unverified" : ""}`}>{activity.verification_status === "needs_review_attraction_identity_and_exact_location_not_verified" ? "Needs verification" : activity.verification_status === "government_source_found_access_not_verified" ? "Source found · access unverified" : ""}</span><span className="activity-entry-fee">{activity.entry_fee_status === "unknown_not_verified" || activity.estimated_entry_fee_per_person === null || activity.estimated_entry_fee_per_person === undefined ? "Entry fee not verified" : toAmount(activity.estimated_entry_fee_per_person) === 0 ? "Free entry" : `${formatCost(activity.estimated_entry_fee_per_person)} / person`}</span></div></div>)}</div>
              {Array.isArray(day.schedule) && day.schedule.some(
                (block) => block.type === "meal" || block.type === "rest"
              ) && (
                <section className="day-breaks" aria-label={`Meal and rest suggestions for day ${day.day}`}>
                  <div className="day-breaks-heading">
                    <strong>Meal and rest suggestions</strong>
                    <small>Planning suggestions, not reservations</small>
                  </div>
                  <div className="day-breaks-list">
                    {day.schedule
                      .filter((block) => block.type === "meal" || block.type === "rest")
                      .map((block, index) => (
                        <div className="day-break-item" key={`${day.day}-${block.type}-${index}`}>
                          <span className="day-break-time">
                            {block.start_time && block.end_time
                              ? `${block.start_time} – ${block.end_time}`
                              : "Flexible"}
                          </span>
                          <span className="day-break-title">{block.title}</span>
                          <span className="day-break-duration">{block.duration_minutes} min</span>
                        </div>
                      ))}
                  </div>
                </section>
              )}
              {(day.activities || []).length > 1 && (() => {
                const routes = Array.isArray(day.routes) ? day.routes : [];
                return <section className="daily-routes" aria-label={`Travel routes for day ${day.day}`}>
                  <div className="daily-routes-heading">
                    <span className="daily-routes-icon"><Route size={17} /></span>
                    <div>
                      <strong>Travel between attractions</strong>
                      <small>Estimated road routes between consecutive stops</small>
                    </div>
                  </div>
                  {routes.length > 0 ? (
                    <div className="daily-routes-list">
                      {routes.map((route, routeIndex) => {
                        const hasEstimate =
                          route.status === "estimated" &&
                          Number.isFinite(route.distance_km) &&
                          Number.isFinite(route.duration_minutes);
                        return <div className="daily-route-card" key={`${day.day}-${route.from_attraction}-${route.to_attraction}-${routeIndex}`}>
                          <div className="daily-route-pair">
                            <strong className="daily-route-from">{route.from_attraction}</strong>
                            <span className="daily-route-to-pill"><ArrowRight size={11} /> to</span>
                            <strong className="daily-route-to">{route.to_attraction}</strong>
                          </div>
                          {hasEstimate ? (
                            <div className="daily-route-estimates">
                              <span className="route-estimate-chip"><Route size={13} /> {route.distance_km.toFixed(1)} km</span>
                              <span className="route-estimate-chip"><Clock size={13} /> About {Math.round(route.duration_minutes)} min driving</span>
                            </div>
                          ) : (
                            <p className="daily-route-unavailable">Road distance and driving time are unavailable for this connection.</p>
                          )}
                          <div className="daily-route-links">
                            {route.google_maps_url && (
                              <a href={route.google_maps_url} target="_blank" rel="noopener noreferrer" className="route-nav-btn driving-btn" title="Open driving directions in Google Maps">
                                <Navigation size={13} /> Driving directions <ExternalLink size={11} />
                              </a>
                            )}
                            {route.walking_maps_url && (
                              <a href={route.walking_maps_url} target="_blank" rel="noopener noreferrer" className="route-nav-btn walking-btn" title="Open walking directions in Google Maps">
                                <Footprints size={13} /> Walking directions <ExternalLink size={11} />
                              </a>
                            )}
                          </div>
                        </div>;
                      })}
                    </div>
                  ) : (
                    <p className="daily-route-unavailable">Route estimates are unavailable because valid coordinates were not available for these stops.</p>
                  )}
                  <p className="daily-routes-disclaimer">Driving estimates use OpenStreetMap routing when available. They do not include live traffic and may differ from actual journey times. Only routes with usable location coordinates can be shown.</p>
                </section>;
              })()}
              {day.estimated_costs && (() => {
                const costs = day.estimated_costs;
                const people = Math.max(1, toAmount(itinerary.travelers, 1));
                const activitiesCost = getCostValue(costs, "attraction_and_activity_cost_per_person", "attractions_and_activities_per_person");
                const foodCost = getCostValue(costs, "food_cost_per_person", "food_per_person");
                const transportCost = getCostValue(costs, "local_transport_cost_per_person", "local_transport_per_person");
                const hasUnknownEntryFees = (day.activities || []).some((activity) =>
                  activity.entry_fee_status === "unknown_not_verified" ||
                  activity.estimated_entry_fee_per_person == null
                );
                const total = getCostValue(costs, "estimated_total_for_travelers") || getCostValue(costs, "estimated_total_per_person") * people;
                return <div className="day-cost-breakdown">
                  <div className="day-cost-heading"><span><Wallet size={15} /> Day {day.day} cost estimate</span><strong>{formatCost(total)}</strong></div>
                  <div className="day-cost-grid">
                    <div>
                      <span>Activities & entry</span>
                      {hasUnknownEntryFees ? (
                        <>
                          <strong>Unknown fees excluded</strong>
                          <small>{activitiesCost > 0 ? `Known estimates: ${formatCost(activitiesCost)} / person` : "No verified fee estimate"}</small>
                        </>
                      ) : (
                        <>
                          <strong>{formatCost(activitiesCost * people)}</strong>
                          <small>{formatCost(activitiesCost)} / person</small>
                        </>
                      )}
                    </div>
                    <div><span>Food</span><strong>{formatCost(foodCost * people)}</strong><small>{formatCost(foodCost)} / person</small></div>
                    <div><span>Local transport</span><strong>{formatCost(transportCost * people)}</strong><small>{formatCost(transportCost)} / person</small></div>
                  </div>
                  {costs.note && <p>{costs.note}</p>}
                </div>;
              })()}
            </article>)}
          </div>
          {itinerary.notice && <div className="demo-notice"><Sparkles size={18} /><p>{itinerary.notice}</p></div>}
        </section>}


        {!itinerary && currentPage === "itinerary" && <section className="results-section itinerary-empty-state" id="results-empty">
          <div className="history-empty"><span className="history-empty-icon"><Compass size={27} /></span><h2>Your journey starts here.</h2><p>You haven’t generated an itinerary yet. Choose a destination and let VoyageAI help plan your trip.</p><button type="button" className="primary-button" onClick={() => navigateToPage("planner")}>Plan a trip <ArrowUpRight size={17} /></button></div>
        </section>}

        <section className={`history-section ${currentPage !== "trips" ? "page-hidden" : ""}`} id="my-trips">
          <div className="history-header">
            <div>
              <span className="eyebrow"><span className="eyebrow-line" /> YOUR TRAVEL COLLECTION</span>
              <h2>My <em>saved trips.</em></h2>
              <p>Keep your favorite itineraries close, ready whenever you need them.</p>
            </div>
            <button type="button" className="download-button" onClick={loadSavedTrips} disabled={historyLoading}>
              {historyLoading ? "Refreshing..." : "Refresh trips"}
            </button>
          </div>
          {historyMessage && <div className="history-success" role="status"><Check size={17} /><span>{historyMessage}</span></div>}
          {historyError && <div className="error-message" role="alert"><AlertCircle size={18} /><span>{historyError}</span></div>}
          <div className="history-toolbar">
            <span>{savedTrips.length} {savedTrips.length === 1 ? "trip" : "trips"} saved</span>
            {authUser && (
              <button type="button" className="history-refresh-link" onClick={loadSavedTrips} disabled={historyLoading}>
                Load saved trips
              </button>
            )}
          </div>
          {!authUser ? (
            <div className="history-empty">
              <span className="history-empty-icon"><ShieldCheck size={27} /></span>
              <h3>Your trips, kept together.</h3>
              <p>Sign in or create an account above to view and manage your saved trips.</p>
            </div>
          ) : historyLoading && savedTrips.length === 0 ? (
            <div className="history-empty"><LoaderCircle className="spinner" size={25} /><p>Loading your saved trips...</p></div>
          ) : savedTrips.length === 0 ? (
            <div className="history-empty"><span className="history-empty-icon"><Plane size={27} /></span><h3>Your next adventure belongs here.</h3><p>Create an itinerary and choose Save trip to build your collection.</p><button type="button" className="primary-button" onClick={() => navigateToPage("planner")}>Plan a trip <ArrowUpRight size={17} /></button></div>
          ) : (
            <div className="saved-trips-grid">
              {savedTrips.map(savedTrip => {
                // GET /api/trips wraps itinerary fields inside `trip`; support both shapes.
                const trip = savedTrip.trip || savedTrip;
                const tripDestination = trip.destination || savedTrip.destination || "Untitled destination";
                const tripDate = trip.start_date || trip.startDate || "Date not set";
                const tripDays = trip.days ?? trip.duration ?? "—";
                const tripTravelers = trip.travelers ?? "—";
                const tripBudget = trip.budget ?? trip.budget_summary?.provided_budget ?? 0;
                return (
                  <article className="saved-trip-card" key={savedTrip.id}>
                    <div className="saved-trip-icon"><MapPin size={21} /></div>
                    <div className="saved-trip-content">
                      <span className="saved-trip-label">SAVED TRIP #{savedTrip.id}</span>
                      <h3>{tripDestination}</h3>
                      <p className="saved-trip-date"><CalendarDays size={14} /> {tripDate}</p>
                      <div className="saved-trip-meta"><span><Clock size={14} /> {tripDays} days</span><span><Users size={14} /> {tripTravelers} travelers</span><span><IndianRupee size={14} /> {formatRupees(tripBudget)}</span></div>
                      <div className="saved-trip-actions"><button type="button" className="saved-trip-open" onClick={() => openSavedTrip(savedTrip.id)}>Open itinerary <ArrowUpRight size={15} /></button><button type="button" className="saved-trip-delete" onClick={() => deleteSavedTrip(savedTrip.id)} aria-label={`Delete trip to ${tripDestination}`}>Delete</button></div>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </section>

        <section className={`closing-banner ${currentPage !== "discover" ? "page-hidden" : ""}`}><div className="closing-art"><Mountain size={35} /><span className="closing-sun" /></div><div><span className="eyebrow">THE WORLD IS WAITING</span><h2>Go places. <em>Find yourself.</em></h2><p>Collect moments, not just miles.</p></div><button type="button" className="closing-link" onClick={() => navigateToPage("planner")}>Start dreaming <ArrowUpRight size={17} /></button></section>
      </main>

      <footer className="footer"><button type="button" onClick={() => navigateToPage("discover")} className="brand brand-button"><span className="brand-mark"><Plane size={18} fill="currentColor" /></span><span>voyage<span className="brand-ai">ai</span></span></button><p>Thoughtful trips. Unforgettable memories.</p><span>© {new Date().getFullYear()} VoyageAI</span></footer>
    </div>
  );
}

export default App;
