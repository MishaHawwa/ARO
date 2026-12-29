import React, { useState, useEffect, useRef, useCallback } from 'react';
import io from 'socket.io-client';
import { MapContainer, TileLayer, Marker, Popup, Polyline, useMap } from 'react-leaflet';
import L from 'leaflet';
import 'leaflet/dist/leaflet.css';
import useLocationTracking from './hooks/useLocationTracking';
import {
  fetchRoadRoute,
  normalizeRoutePoints,
  analyzePositionOnPolyline,
  haversineMeters,
  formatReadableEta,
  formatDistanceDisplay
} from './utils/routing';

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'https://aro-backend-tvkq.onrender.com';
const GOOGLE_MAPS_KEY = import.meta.env.VITE_GOOGLE_MAPS_API_KEY || '';

delete L.Icon.Default.prototype._getIconUrl;
L.Icon.Default.mergeOptions({
  iconRetinaUrl: 'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.7.1/images/marker-icon-2x.png',
  iconUrl: 'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.7.1/images/marker-icon.png',
  shadowUrl: 'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.7.1/images/marker-shadow.png',
});

// Pure Web Audio API Oscillating Two-Tone Emergency Siren (No external mp3 required)
class EmergencySiren {
  constructor() {
    this.audioCtx = null;
    this.oscillator = null;
    this.gainNode = null;
    this.intervalId = null;
    this.isPlaying = false;
  }

  start() {
    if (this.isPlaying) return;
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      this.audioCtx = new AudioCtx();
      if (this.audioCtx.state === 'suspended') {
        this.audioCtx.resume().catch(() => {});
      }

      this.gainNode = this.audioCtx.createGain();
      this.gainNode.gain.setValueAtTime(0.2, this.audioCtx.currentTime);
      this.gainNode.connect(this.audioCtx.destination);

      this.oscillator = this.audioCtx.createOscillator();
      this.oscillator.type = 'sawtooth';
      this.oscillator.frequency.setValueAtTime(720, this.audioCtx.currentTime);
      this.oscillator.connect(this.gainNode);
      this.oscillator.start();

      this.isPlaying = true;

      let high = false;
      this.intervalId = setInterval(() => {
        if (!this.isPlaying || !this.audioCtx || !this.oscillator) return;
        high = !high;
        const targetFreq = high ? 960 : 720;
        try {
          this.oscillator.frequency.cancelScheduledValues(this.audioCtx.currentTime);
          this.oscillator.frequency.exponentialRampToValueAtTime(targetFreq, this.audioCtx.currentTime + 0.32);
        } catch (e) {}
      }, 350);
    } catch (e) {
      console.warn('[EmergencySiren]:', e);
    }
  }

  stop() {
    this.isPlaying = false;
    if (this.intervalId) {
      clearInterval(this.intervalId);
      this.intervalId = null;
    }
    if (this.oscillator) {
      try {
        this.oscillator.stop();
        this.oscillator.disconnect();
      } catch (e) {}
      this.oscillator = null;
    }
    if (this.audioCtx) {
      try {
        this.audioCtx.close();
      } catch (e) {}
      this.audioCtx = null;
    }
  }
}

// Rotatable Google Maps-style navigation arrow/ambulance icon
const createAmbulanceIcon = (heading = 0) => L.divIcon({
  className: 'rotatable-driver-ambulance-marker',
  html: `
    <div style="
      width: 44px;
      height: 44px;
      display: flex;
      align-items: center;
      justify-content: center;
      transform: rotate(${heading || 0}deg);
      transition: transform 0.3s cubic-bezier(0.2, 0, 0, 1);
    ">
      <div style="
        background: #d32f2f;
        color: white;
        border: 2px solid white;
        border-radius: 50%;
        width: 38px;
        height: 38px;
        display: flex;
        align-items: center;
        justify-content: center;
        box-shadow: 0 4px 12px rgba(0,0,0,0.35);
        font-size: 20px;
      ">
        🚑
      </div>
    </div>
  `,
  iconSize: [44, 44],
  iconAnchor: [22, 22]
});

// Google Maps-Style Live Camera Follower & User Drag Detector
function CameraFollower({ location, isFollowing, onUserPan }) {
  const map = useMap();

  useEffect(() => {
    if (!map) return;
    const handleDragStart = () => {
      if (onUserPan) onUserPan();
    };
    map.on('dragstart', handleDragStart);
    return () => {
      map.off('dragstart', handleDragStart);
    };
  }, [map, onUserPan]);

  useEffect(() => {
    if (!map || !location || !isFollowing) return;
    map.panTo([location.lat, location.lng], {
      animate: true,
      duration: 0.8,
      easeLinearity: 0.25
    });
  }, [map, location?.lat, location?.lng, isFollowing]);

  return null;
}

const patientPinIcon = L.divIcon({
  className: 'driver-patient-marker',
  html: `<div style="background:#ef4444;color:white;border:2px solid white;border-radius:50%;width:34px;height:34px;display:flex;align-items:center;justify-content:center;box-shadow:0 4px 10px rgba(0,0,0,0.3);font-size:17px;">📍</div>`,
  iconSize: [34, 34],
  iconAnchor: [17, 34]
});

const hospitalPinIcon = L.divIcon({
  className: 'driver-hospital-marker',
  html: `<div style="background:#10b981;color:white;border:2px solid white;border-radius:50%;width:34px;height:34px;display:flex;align-items:center;justify-content:center;box-shadow:0 4px 10px rgba(0,0,0,0.3);font-size:17px;">🏥</div>`,
  iconSize: [34, 34],
  iconAnchor: [17, 34]
});

// Automatically frame both origin, destination, and route polyline without forcing manual zoom
function RouteBoundsFitter({ start, end, routePoints = [], fitTrigger = 0, disabled = false }) {
  const map = useMap();
  const lastFitKeyRef = useRef('');

  useEffect(() => {
    if (!map || disabled) return;
    const pts = [];
    if (start?.lat && start?.lng) pts.push([start.lat, start.lng]);
    if (end?.lat && end?.lng) pts.push([end.lat, end.lng]);

    if (Array.isArray(routePoints) && routePoints.length >= 2) {
      const step = Math.max(1, Math.floor(routePoints.length / 20));
      for (let i = 0; i < routePoints.length; i += step) {
        pts.push(routePoints[i]);
      }
      pts.push(routePoints[routePoints.length - 1]);
    }

    if (pts.length === 0) return;

    const fitKey = `${fitTrigger}:${start ? '1' : '0'}:${end ? `${end.lat.toFixed(3)},${end.lng.toFixed(3)}` : '0'}:${routePoints.length > 1 ? 1 : 0}`;
    if (fitKey === lastFitKeyRef.current) return;
    lastFitKeyRef.current = fitKey;

    try {
      if (pts.length >= 2) {
        map.fitBounds(pts, { padding: [55, 55], maxZoom: 16, animate: true });
      } else {
        map.setView(pts[0], 14);
      }
    } catch (e) {}
  }, [map, start?.lat, start?.lng, end?.lat, end?.lng, routePoints, fitTrigger, disabled]);

  return null;
}

// Optional Google Maps Component whenever VITE_GOOGLE_MAPS_API_KEY is supplied
function GoogleMapsNavigation({ start, end, heading = 0, isFollowing, onUserPan, onRecenter }) {
  const containerRef = useRef(null);
  const mapRef = useRef(null);
  const markerRef = useRef(null);
  const directionsRendererRef = useRef(null);

  useEffect(() => {
    if (!GOOGLE_MAPS_KEY) return;

    const scriptId = 'google-maps-sdk';
    const initMap = () => {
      if (!window.google || !containerRef.current) return;
      const gMap = new window.google.maps.Map(containerRef.current, {
        center: { lat: start.lat, lng: start.lng },
        zoom: 16,
        disableDefaultUI: false,
        zoomControl: true,
        streetViewControl: false,
        fullscreenControl: false
      });

      new window.google.maps.TrafficLayer().setMap(gMap);

      gMap.addListener('dragstart', () => {
        if (onUserPan) onUserPan();
      });

      mapRef.current = gMap;

      const marker = new window.google.maps.Marker({
        position: { lat: start.lat, lng: start.lng },
        map: gMap,
        title: 'Ambulance Unit',
        icon: {
          path: window.google.maps.SymbolPath.FORWARD_CLOSED_ARROW,
          scale: 6,
          fillColor: '#d32f2f',
          fillOpacity: 1,
          strokeColor: '#ffffff',
          strokeWeight: 2,
          rotation: heading || 0
        }
      });
      markerRef.current = marker;

      const directionsService = new window.google.maps.DirectionsService();
      const directionsRenderer = new window.google.maps.DirectionsRenderer({
        map: gMap,
        suppressMarkers: true,
        polylineOptions: {
          strokeColor: '#2563eb',
          strokeWeight: 6,
          strokeOpacity: 0.9
        }
      });
      directionsRendererRef.current = directionsRenderer;

      if (end) {
        directionsService.route(
          {
            origin: { lat: start.lat, lng: start.lng },
            destination: { lat: end.lat, lng: end.lng },
            travelMode: window.google.maps.TravelMode.DRIVING
          },
          (result, status) => {
            if (status === 'OK') {
              directionsRenderer.setDirections(result);
            }
          }
        );
      }
    };

    if (window.google && window.google.maps) {
      initMap();
    } else if (!document.getElementById(scriptId)) {
      const script = document.createElement('script');
      script.id = scriptId;
      script.src = `https://maps.googleapis.com/maps/api/js?key=${GOOGLE_MAPS_KEY}&libraries=places`;
      script.async = true;
      script.defer = true;
      script.onload = initMap;
      document.head.appendChild(script);
    }
  }, []);

  useEffect(() => {
    if (!mapRef.current || !start) return;
    if (markerRef.current) {
      markerRef.current.setPosition({ lat: start.lat, lng: start.lng });
      markerRef.current.setIcon({
        path: window.google.maps.SymbolPath.FORWARD_CLOSED_ARROW,
        scale: 6,
        fillColor: '#d32f2f',
        fillOpacity: 1,
        strokeColor: '#ffffff',
        strokeWeight: 2,
        rotation: heading || 0
      });
    }
    if (isFollowing) {
      mapRef.current.panTo({ lat: start.lat, lng: start.lng });
    }
  }, [start?.lat, start?.lng, heading, isFollowing]);

  return (
    <div style={{ position: 'relative', width: '100%', height: '100%' }}>
      <div ref={containerRef} style={{ width: '100%', height: '100%' }} />
      {!isFollowing && (
        <button
          onClick={onRecenter}
          style={{
            position: 'absolute',
            bottom: '24px',
            right: '24px',
            zIndex: 1000,
            background: '#2563eb',
            color: 'white',
            border: 'none',
            borderRadius: '30px',
            padding: '10px 18px',
            fontWeight: 'bold',
            fontSize: '0.9rem',
            cursor: 'pointer',
            boxShadow: '0 4px 14px rgba(37, 99, 235, 0.4)'
          }}
        >
          📍 Recenter Camera
        </button>
      )}
    </div>
  );
}

const FLEET_UNITS = [
  { id: 'b1c0d054-8d8a-42d6-b4fc-aecfb77f0007', alias: 'Unit KA-B1C0', label: 'Bhatkal Main Road' },
  { id: 'b1c0d054-8d8a-42d6-b4fc-aecfb77f0008', alias: 'Unit KA-B1C1', label: 'Bhatkal Coastal' },
  { id: 'b2d0b054-8d8a-42d6-b4fc-aecfb77f36d0', alias: 'Unit KA-B2D0', label: 'Bhatkal Emergency Unit' },
  { id: 'b1c0d054-8d8a-42d6-b4fc-aecfb77f0009', alias: 'Unit KA-B1C2', label: 'Bhatkal Taluk Hospital' },
  { id: 'h1c0d054-8d8a-42d6-b4fc-aecfb77f0005', alias: 'Unit KA-H1C0', label: 'Honnavar Port' },
  { id: 'h1c0d054-8d8a-42d6-b4fc-aecfb77f0006', alias: 'Unit KA-H1C1', label: 'Honnavar Taluk Center' },
  { id: 'a1c0d054-8d8a-42d6-b4fc-aecfb77f0002', alias: 'Unit KA-A1C0', label: 'Mangalore Kadri' },
  { id: 'a1c0d054-8d8a-42d6-b4fc-aecfb77f0003', alias: 'Unit KA-A1C1', label: 'Mangalore Kankanady' }
];

const formatAmbulanceAlias = (uuid) => {
  if (!uuid) return '';
  const match = FLEET_UNITS.find(u => u.id === uuid);
  if (match) return `${match.alias} (${match.label})`;
  const part1 = uuid.substring(0, 4).toUpperCase();
  const part2 = uuid.substring(4, 6).toUpperCase();
  return `KA-${part1}-${part2}`;
};

export default function App() {
  const [isLoggedIn, setIsLoggedIn] = useState(false);
  const [ambulanceId, setAmbulanceId] = useState('b1c0d054-8d8a-42d6-b4fc-aecfb77f0007');
  const [socket, setSocket] = useState(null);
  const [socketStatus, setSocketStatus] = useState('disconnected'); // connected, reconnecting, disconnected
  const [status, setStatus] = useState('idle');
  const [assignment, setAssignment] = useState(null);
  const [erBayNotice, setErBayNotice] = useState(null);
  const [myLocation, setMyLocation] = useState(null);
  const [liveGps, setLiveGps] = useState(null);
  const [lastGpsTime, setLastGpsTime] = useState(null);
  const [secondsSinceGps, setSecondsSinceGps] = useState(0);
  const [isAlarmSounding, setIsAlarmSounding] = useState(false);
  const [isFollowing, setIsFollowing] = useState(false);
  const [fitTrigger, setFitTrigger] = useState(0);
  const [isPinging, setIsPinging] = useState(false);
  const [roadRoute, setRoadRoute] = useState([]);
  const [isLoadingRoute, setIsLoadingRoute] = useState(false);
  const [routeError, setRouteError] = useState(null);
  const [routeSource, setRouteSource] = useState(null);
  const [routeInfo, setRouteInfo] = useState({
    totalDistanceKm: null,
    totalDistanceMeters: null,
    totalDurationSeconds: null,
    distanceKm: null,
    distanceMeters: null,
    etaMins: null,
    etaSeconds: null
  });

  const mapInstanceRef = useRef(null);
  const latestRouteGeometryRef = useRef(null);
  const lastRouteFetchTimeRef = useRef(0);
  const lastRouteOriginRef = useRef(null);
  const lastRouteDestRef = useRef(null);
  const lastRoutePhaseRef = useRef(null);
  const isFetchingRouteRef = useRef(false);
  const lastGpsEpochRef = useRef(null);
  const [routeRetryNonce, setRouteRetryNonce] = useState(0);
  const sirenRef = useRef(null);
  if (!sirenRef.current) {
    sirenRef.current = new EmergencySiren();
  }

  const liveGpsRef = useRef(null);
  const socketRef = useRef(socket);
  const ambulanceIdRef = useRef(ambulanceId);
  const assignmentRef = useRef(assignment);
  const statusRef = useRef(status);

  useEffect(() => {
    socketRef.current = socket;
    ambulanceIdRef.current = ambulanceId;
    assignmentRef.current = assignment;
    statusRef.current = status;
    liveGpsRef.current = liveGps;
  });

  const isDebugMode = typeof window !== 'undefined' && window.location.search.includes('debug=true');

  // Track elapsed seconds since last confirmed GPS fix
  useEffect(() => {
    const timer = setInterval(() => {
      if (lastGpsEpochRef.current) {
        setSecondsSinceGps(Math.max(0, Math.floor((Date.now() - lastGpsEpochRef.current) / 1000)));
      }
    }, 1000);
    return () => clearInterval(timer);
  }, []);

  // Top-Level Continuous Hardware GPS Acquisition (strictly eliminates stale coordinates)
  useEffect(() => {
    if (!navigator.geolocation) return;

    const handleGpsUpdate = (pos) => {
      const lat = pos.coords.latitude;
      const lng = pos.coords.longitude;
      if (typeof lat !== 'number' || typeof lng !== 'number' || isNaN(lat) || isNaN(lng)) return;

      const accuracy = pos.coords.accuracy ? Math.round(pos.coords.accuracy * 10) / 10 : null;
      const speedKmh = pos.coords.speed && pos.coords.speed > 0 ? Math.round(pos.coords.speed * 3.6 * 10) / 10 : 0;
      const heading = pos.coords.heading && !isNaN(pos.coords.heading) && pos.coords.heading >= 0 ? Math.round(pos.coords.heading) : 0;
      const timestamp = new Date().toISOString();

      const gpsData = { lat, lng, heading, speed: speedKmh, accuracy, timestamp };
      setLiveGps(gpsData);
      setMyLocation({ lat, lng });
      setLastGpsTime(timestamp);
      lastGpsEpochRef.current = Date.now();
      setSecondsSinceGps(0);
      liveGpsRef.current = gpsData;

      const curSocket = socketRef.current;
      const curAmbId = ambulanceIdRef.current;
      const curAssignment = assignmentRef.current;
      const curTripId = curAssignment?.trip_id || (curAssignment?.emergency_id ? `trip_${curAssignment.emergency_id}` : undefined);
      const curStatus = statusRef.current;

      if (curSocket && curSocket.connected) {
        const payload = {
          ambulanceId: curAmbId,
          ambulance_id: curAmbId,
          emergencyId: curAssignment?.emergency_id,
          emergency_id: curAssignment?.emergency_id,
          tripId: curTripId,
          trip_id: curTripId,
          role: 'driver',
          lat,
          lng,
          latitude: lat,
          longitude: lng,
          location: { lat, lng },
          accuracy,
          speed: speedKmh,
          speed_unit: 'kmh',
          heading,
          timestamp,
          status: curStatus,
          route_geometry: latestRouteGeometryRef.current
        };
        curSocket.emit('update_location', payload);
        curSocket.emit('ambulance:location:update', payload);
      }

      if (curAmbId) {
        fetch(`${API_BASE_URL}/api/ambulances/${curAmbId}/location`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            ambulance_id: curAmbId,
            emergency_id: curAssignment?.emergency_id,
            lat,
            lng,
            accuracy,
            heading,
            speed: speedKmh,
            timestamp
          })
        }).catch(() => {
          fetch(`${API_BASE_URL}/api/ambulance/${curAmbId}/location`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              ambulance_id: curAmbId,
              emergency_id: curAssignment?.emergency_id,
              lat,
              lng,
              accuracy,
              heading,
              speed: speedKmh,
              timestamp
            })
          }).catch(() => {});
        });
      }
    };

    navigator.geolocation.getCurrentPosition(
      handleGpsUpdate,
      (err) => console.warn('[Ambulance App] Initial GPS error:', err.message),
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 }
    );

    const watchId = navigator.geolocation.watchPosition(
      handleGpsUpdate,
      (err) => console.warn('[Ambulance App] watchPosition error:', err.message),
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 }
    );

    return () => navigator.geolocation.clearWatch(watchId);
  }, []);

  // Immediate hardware GPS acquisition to eliminate seeded coordinates
  const acquireHardwareGps = useCallback(() => {
    if (!navigator.geolocation) return;
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const lat = pos.coords.latitude;
        const lng = pos.coords.longitude;
        const loc = { lat, lng };
        setMyLocation(loc);
        console.log('[Ambulance App] Live hardware GPS locked:', loc);

        if (socket && socket.connected) {
          const payload = {
            ambulanceId,
            ambulance_id: ambulanceId,
            emergencyId: assignment?.emergency_id || assignment?.emergencyId,
            emergency_id: assignment?.emergency_id || assignment?.emergencyId,
            latitude: lat,
            longitude: lng,
            location: loc,
            accuracy: pos.coords.accuracy,
            speed: pos.coords.speed || 0,
            heading: pos.coords.heading || 0,
            timestamp: new Date().toISOString(),
            status,
            route_geometry: latestRouteGeometryRef.current
          };
          socket.emit('update_location', payload);
          socket.emit('ambulance:location:update', payload);
        }

        // Direct REST update to immediately overwrite seeded backend Anjumanabad coordinates
        fetch(`${API_BASE_URL}/api/ambulances/${ambulanceId}/location`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            ambulance_id: ambulanceId,
            emergency_id: assignment?.emergency_id,
            lat,
            lng,
            accuracy: pos.coords.accuracy,
            timestamp: new Date().toISOString()
          })
        }).catch(() => {
          fetch(`${API_BASE_URL}/api/ambulance/${ambulanceId}/location`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              ambulance_id: ambulanceId,
              emergency_id: assignment?.emergency_id,
              lat,
              lng,
              accuracy: pos.coords.accuracy,
              timestamp: new Date().toISOString()
            })
          }).catch(() => {});
        });
      },
      (err) => {
        console.warn('[Ambulance App] Hardware GPS fix warning:', err.message);
      },
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 }
    );
  }, [ambulanceId, socket, assignment?.emergency_id, status]);

  // Unified Location Tracking Hook
  const {
    isTracking,
    trackingStatus,
    currentLocation,
    packetCount,
    telemetry,
    errorMessage,
    startTracking,
    stopTracking
  } = useLocationTracking({
    socket,
    ambulanceId,
    emergencyId: assignment?.emergency_id || assignment?.emergencyId,
    trackingToken: assignment?.tracking_token || assignment?.trackingToken,
    status,
    enabled: isLoggedIn,
    transmissionInterval: 2000,
    minDistanceMeters: 1.0,
    onLocationUpdate: ({ location }) => {
      setMyLocation(location);
    }
  });

  // Acquire hardware GPS on mount, unit switch, and shift start
  useEffect(() => {
    acquireHardwareGps();
  }, [acquireHardwareGps]);

  useEffect(() => {
    if (ambulanceId) acquireHardwareGps();
  }, [ambulanceId, acquireHardwareGps]);

  useEffect(() => {
    if (isLoggedIn) acquireHardwareGps();
  }, [isLoggedIn, acquireHardwareGps]);

  // Pulse green indicator on every emitted packet
  useEffect(() => {
    if (packetCount > 0) {
      setIsPinging(true);
      const timer = setTimeout(() => setIsPinging(false), 450);
      return () => clearTimeout(timer);
    }
  }, [packetCount]);

  // Sync currentLocation
  useEffect(() => {
    if (currentLocation && !myLocation) {
      setMyLocation(currentLocation);
    }
  }, [currentLocation, myLocation]);

  // Socket connection lifecycle
  useEffect(() => {
    if (isLoggedIn) {
      setSocketStatus('reconnecting');
      const newSocket = io(API_BASE_URL, {
        reconnection: true,
        reconnectionAttempts: Infinity,
        reconnectionDelay: 1000,
        reconnectionDelayMax: 5000
      });
      setSocket(newSocket);

      const subscribeDriverRooms = () => {
        const curLive = liveGpsRef.current || myLocation;
        newSocket.emit('join_ambulance', {
          ambulance_id: ambulanceId,
          ambulanceId,
          lat: curLive?.lat,
          lng: curLive?.lng
        });
        const activeEmgId = assignmentRef.current?.emergency_id || assignmentRef.current?.emergencyId;
        if (activeEmgId) {
          newSocket.emit('join_trip', { tripId: `trip_${activeEmgId}` });
        }
        acquireHardwareGps();
      };

      newSocket.on('connect', () => {
        console.log('[Ambulance App] Connected to backend');
        setSocketStatus('connected');
        if (typeof window !== 'undefined' && 'Notification' in window && Notification.permission === 'default') {
          Notification.requestPermission().catch(() => {});
        }
        subscribeDriverRooms();
      });

      newSocket.on('reconnect', () => {
        console.log('[Ambulance App] Reconnected to backend');
        setSocketStatus('connected');
        subscribeDriverRooms();
      });

      newSocket.on('disconnect', () => {
        console.warn('[Ambulance App] Disconnected from backend');
        setSocketStatus('reconnecting');
      });

      newSocket.on('new_assignment', (data) => {
        console.log('[Ambulance App] New assignment received:', data);
        setAssignment(data);
        setStatus('assigned');
        setIsFollowing(false);
        setFitTrigger(n => n + 1);
        setRouteError(null);

        const pts = normalizeRoutePoints(data.route_geometry);
        if (pts.length >= 2) {
          setRoadRoute(pts);
          setRouteSource('osrm');
          latestRouteGeometryRef.current = pts;
          lastRouteFetchTimeRef.current = Date.now();
          lastRouteDestRef.current = data.patient_location || null;
          lastRoutePhaseRef.current = 'assigned';
        } else {
          setRoadRoute([]);
          setRouteSource(null);
          latestRouteGeometryRef.current = null;
          lastRouteFetchTimeRef.current = 0;
        }

        const tripId = data.trip_id || `trip_${data.emergency_id}`;
        newSocket.emit('join_trip', { tripId });

        // Trigger audible emergency siren alarm tone
        if (sirenRef.current) {
          sirenRef.current.start();
          setIsAlarmSounding(true);
        }

        // Native browser Notification API
        if (typeof window !== 'undefined' && 'Notification' in window && Notification.permission === 'granted') {
          try {
            new Notification('🚨 NEW EMERGENCY DISPATCH', {
              body: `${data.emergency_type} (${data.severity || 'Urgent'}) — Destination: ${data.hospital_name || data.hospital?.name || 'Hospital'}`,
              tag: `emergency_${data.emergency_id}`
            });
          } catch (e) {}
        }

        // Mobile haptic vibration
        if (typeof navigator !== 'undefined' && 'vibrate' in navigator) {
          try {
            navigator.vibrate([500, 200, 500, 200, 500]);
          } catch (e) {}
        }

        // Emit driver's live GPS to the trip room immediately so backend drops any seeded position
        const curLive = liveGpsRef.current;
        if (curLive) {
          newSocket.emit('update_location', {
            ambulance_id: ambulanceId,
            ambulanceId: ambulanceId,
            tripId,
            trip_id: tripId,
            emergency_id: data.emergency_id,
            emergencyId: data.emergency_id,
            role: 'driver',
            lat: curLive.lat,
            lng: curLive.lng,
            latitude: curLive.lat,
            longitude: curLive.lng,
            location: { lat: curLive.lat, lng: curLive.lng },
            heading: curLive.heading,
            speed: curLive.speed,
            speed_unit: 'kmh',
            accuracy: curLive.accuracy,
            timestamp: new Date().toISOString()
          });
        }

        const dKm = data.distance ?? data.distance_km ?? null;
        const totKm = data.total_distance_km ?? dKm;
        const dMeters = data.distance_meters ?? (dKm !== null ? Math.round(dKm * 1000) : null);
        const totMeters = data.total_distance_meters ?? (totKm !== null ? Math.round(totKm * 1000) : dMeters);
        const etaS = data.eta_seconds ?? (data.eta !== undefined ? data.eta * 60 : null);
        setRouteInfo(prev => ({
          ...prev,
          totalDistanceKm: totKm ?? prev.totalDistanceKm,
          totalDistanceMeters: totMeters ?? prev.totalDistanceMeters,
          totalDurationSeconds: etaS ?? prev.totalDurationSeconds,
          distanceKm: dKm ?? prev.distanceKm,
          distanceMeters: dMeters ?? prev.distanceMeters,
          etaMins: data.eta ?? prev.etaMins,
          etaSeconds: etaS ?? prev.etaSeconds
        }));
      });

      const applyTelemetryBroadcast = (update) => {
        if (!update) return;
        const curEmgId = assignmentRef.current?.emergency_id || assignmentRef.current?.emergencyId;
        const upEmgId = update.emergencyId || update.emergency_id;
        if (curEmgId && upEmgId && String(upEmgId) !== String(curEmgId)) return;

        if (update.role === 'citizen') {
          const patLat = update.lat !== undefined ? update.lat : update.latitude;
          const patLng = update.lng !== undefined ? update.lng : update.longitude;
          if (typeof patLat === 'number' && typeof patLng === 'number') {
            setAssignment(prev => prev ? ({
              ...prev,
              patient_location: { lat: patLat, lng: patLng }
            }) : prev);
          }
        }

        if (Array.isArray(update.route_geometry) && update.route_geometry.length >= 2) {
          const pts = normalizeRoutePoints(update.route_geometry);
          if (pts.length >= 2) {
            setRoadRoute(pts);
            setRouteSource(update.route_source || 'osrm');
            setRouteError(null);
            latestRouteGeometryRef.current = pts;
          }
        }

        if (
          update.eta !== undefined ||
          update.eta_seconds !== undefined ||
          update.distance_km !== undefined ||
          update.distanceKm !== undefined ||
          update.distance_meters !== undefined
        ) {
          setRouteInfo(prev => ({
            ...prev,
            totalDistanceKm: update.total_distance_km ?? prev.totalDistanceKm,
            totalDistanceMeters: update.total_distance_meters ?? prev.totalDistanceMeters,
            etaMins: update.eta !== undefined ? update.eta : (update.eta_seconds !== undefined ? Math.max(1, Math.round(update.eta_seconds / 60)) : prev.etaMins),
            etaSeconds: update.eta_seconds ?? prev.etaSeconds,
            distanceKm: update.distance_km ?? update.distanceKm ?? prev.distanceKm,
            distanceMeters: update.distance_meters ?? update.distanceMeters ?? prev.distanceMeters
          }));
        }
      };

      newSocket.on('location_broadcast', applyTelemetryBroadcast);
      newSocket.on('ambulance:location:updated', applyTelemetryBroadcast);
      newSocket.on('ambulance_update', applyTelemetryBroadcast);

      newSocket.on('er_acknowledged', (data) => {
        setErBayNotice({
          prepared: true,
          bay: data.er_bay || 'Bay 1',
          notes: data.notes || 'Intake trauma team standing by'
        });
      });

      newSocket.on('hospital_resources_updated', (data) => {
        if (data.hospital) {
          setAssignment(prev => {
            if (!prev || !prev.hospital) return prev;
            if (String(prev.hospital.id) === String(data.hospital.id) || String(prev.hospital.id) === String(data.hospital_id)) {
              return {
                ...prev,
                hospital: { ...prev.hospital, ...data.hospital }
              };
            }
            return prev;
          });
        }
      });

      newSocket.on('patient_admitted', () => {
        setStatus('arrived_at_hospital');
        setErBayNotice(null);
        setTimeout(() => {
          setAssignment(null);
          setRoadRoute([]);
          latestRouteGeometryRef.current = null;
          setStatus('idle');
        }, 4000);
      });

      return () => {
        setSocketStatus('disconnected');
        newSocket.close();
      };
    } else {
      setSocketStatus('disconnected');
    }
  }, [isLoggedIn, ambulanceId]);

  const activeOrigin = (liveGps ? { lat: liveGps.lat, lng: liveGps.lng } : null) || myLocation || assignment?.ambulance?.location;
  const activeRouteDestination = status === 'en_route_to_hospital' ? assignment?.hospital?.location : assignment?.patient_location;

  // Dynamic OSRM Road Routing with Deviation Detection, Polyline Progress & Zero-Flicker Refresh
  useEffect(() => {
    const isActiveTrip = assignment && (status === 'assigned' || status === 'en_route_to_patient' || status === 'en_route_to_hospital');
    if (!isActiveTrip || !activeOrigin?.lat || !activeOrigin?.lng || !activeRouteDestination?.lat || !activeRouteDestination?.lng) {
      return;
    }

    const phaseChanged = lastRoutePhaseRef.current && lastRoutePhaseRef.current !== status && (status === 'en_route_to_hospital' || status === 'en_route_to_patient');
    const destMovedM = lastRouteDestRef.current
      ? haversineMeters(lastRouteDestRef.current.lat, lastRouteDestRef.current.lng, activeRouteDestination.lat, activeRouteDestination.lng)
      : 0;

    // 1. Live on-polyline progress calculation between routing refreshes
    let deviationM = null;
    if (!phaseChanged && destMovedM < 30 && roadRoute.length >= 2) {
      const analysis = analyzePositionOnPolyline(activeOrigin, roadRoute);
      if (analysis) {
        deviationM = analysis.deviationMeters;
        if (deviationM <= 65) {
          const remMeters = Math.max(10, Math.round(analysis.remainingMeters));
          const remKm = Number((remMeters / 1000).toFixed(1));
          setRouteInfo(prev => {
            const totM = prev.totalDistanceMeters || Math.round(analysis.totalMeters) || remMeters;
            const totS = prev.totalDurationSeconds || (prev.etaSeconds || Math.round((totM / 1000 / 35) * 3600));
            const scaledS = Math.max(30, Math.round((remMeters / Math.max(1, totM)) * totS));
            const scaledM = Math.max(1, Math.round(scaledS / 60));
            return {
              ...prev,
              distanceKm: remKm,
              distanceMeters: remMeters,
              etaMins: scaledM,
              etaSeconds: scaledS
            };
          });
        }
      }
    }

    // 2. Decide whether a fresh OSRM road route request is warranted
    const now = Date.now();
    const elapsedSinceFetch = now - lastRouteFetchTimeRef.current;
    const movedSinceFetchM = lastRouteOriginRef.current
      ? haversineMeters(lastRouteOriginRef.current.lat, lastRouteOriginRef.current.lng, activeOrigin.lat, activeOrigin.lng)
      : 999;

    const needsRoute =
      roadRoute.length < 2 ||
      phaseChanged ||
      destMovedM >= 30 ||
      (deviationM !== null && deviationM > 65 && elapsedSinceFetch >= 10000) ||
      (elapsedSinceFetch >= 20000 && movedSinceFetchM >= 25);

    if (!needsRoute || isFetchingRouteRef.current) {
      return;
    }

    isFetchingRouteRef.current = true;
    lastRouteFetchTimeRef.current = now;
    lastRouteOriginRef.current = { lat: activeOrigin.lat, lng: activeOrigin.lng };
    lastRouteDestRef.current = { lat: activeRouteDestination.lat, lng: activeRouteDestination.lng };
    lastRoutePhaseRef.current = status;

    let cancelled = false;
    setIsLoadingRoute(true);

    fetchRoadRoute(activeOrigin, activeRouteDestination, { backendUrl: API_BASE_URL, timeoutMs: 8000 })
      .then((res) => {
        if (cancelled) return;
        if (res.ok && res.points.length >= 2) {
          const hadRoute = roadRoute.length >= 2;
          setRoadRoute(res.points);
          setRouteSource('osrm');
          setRouteError(null);
          latestRouteGeometryRef.current = res.points;
          setRouteInfo({
            totalDistanceKm: res.distanceKm,
            totalDistanceMeters: res.distanceMeters,
            totalDurationSeconds: res.durationSeconds,
            distanceKm: res.distanceKm,
            distanceMeters: res.distanceMeters,
            etaMins: res.etaMins,
            etaSeconds: res.durationSeconds
          });
          if (!hadRoute || phaseChanged) {
            setFitTrigger(n => n + 1);
          }

          if (socketRef.current && socketRef.current.connected && assignmentRef.current) {
            const emgId = assignmentRef.current.emergency_id;
            socketRef.current.emit('update_location', {
              role: 'driver',
              ambulanceId: ambulanceIdRef.current,
              ambulance_id: ambulanceIdRef.current,
              emergencyId: emgId,
              emergency_id: emgId,
              tripId: `trip_${emgId}`,
              lat: activeOrigin.lat,
              lng: activeOrigin.lng,
              latitude: activeOrigin.lat,
              longitude: activeOrigin.lng,
              route_geometry: res.points,
              route_source: 'osrm',
              distance_km: res.distanceKm,
              total_distance_km: res.distanceKm,
              eta: res.etaMins,
              eta_seconds: res.durationSeconds,
              timestamp: new Date().toISOString()
            });
          }
        } else {
          setRouteError(res.error || 'Road routing unavailable. Retrying...');
          setRouteSource('unavailable');
          // Auto-retry in 6 seconds if we still have no route
          setTimeout(() => {
            if (!cancelled) setRouteRetryNonce(n => n + 1);
          }, 6000);
        }
      })
      .finally(() => {
        isFetchingRouteRef.current = false;
        if (!cancelled) setIsLoadingRoute(false);
      });

    return () => {
      cancelled = true;
    };
  }, [
    assignment?.emergency_id,
    status,
    activeOrigin?.lat,
    activeOrigin?.lng,
    activeRouteDestination?.lat,
    activeRouteDestination?.lng,
    roadRoute.length,
    routeRetryNonce
  ]);

  const respondToAssignment = async (accepted) => {
    try {
      if (sirenRef.current) {
        sirenRef.current.stop();
      }
      setIsAlarmSounding(false);

      if (accepted) {
        acquireHardwareGps();
      }

      const driverOrigin = (liveGpsRef.current ? { lat: liveGpsRef.current.lat, lng: liveGpsRef.current.lng } : null) || myLocation;

      if (socket && assignment) {
        socket.emit('driver_status_update', {
          ambulance_id: ambulanceId,
          emergency_id: assignment.emergency_id,
          status: accepted ? 'en_route_to_patient' : 'idle'
        });

        if (accepted && driverOrigin) {
          socket.emit('update_location', {
            role: 'driver',
            ambulanceId,
            ambulance_id: ambulanceId,
            emergencyId: assignment.emergency_id,
            emergency_id: assignment.emergency_id,
            tripId: assignment.trip_id || `trip_${assignment.emergency_id}`,
            trackingToken: assignment.tracking_token || assignment.trackingToken,
            latitude: driverOrigin.lat,
            longitude: driverOrigin.lng,
            lat: driverOrigin.lat,
            lng: driverOrigin.lng,
            location: driverOrigin,
            accuracy: telemetry.accuracy,
            heading: telemetry.heading,
            speed: telemetry.speed,
            speed_unit: 'kmh',
            timestamp: new Date().toISOString(),
            status: 'en_route_to_patient',
            route_geometry: latestRouteGeometryRef.current
          });
        }
      }

      const resp = await fetch(`${API_BASE_URL}/api/ambulance/${ambulanceId}/respond`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          accepted,
          emergency_id: assignment.emergency_id,
          patient_location: assignment.patient_location,
          emergency_type: assignment.emergency_type,
          severity: assignment.severity,
          hospital: assignment.hospital,
          eta: assignment.eta,
          location: driverOrigin,
          lat: driverOrigin?.lat,
          lng: driverOrigin?.lng,
          speed: telemetry.speed || 0,
          heading: telemetry.heading || 0,
          accuracy: telemetry.accuracy
        })
      });
      const respJson = resp.ok ? await resp.json() : null;

      if (accepted) {
        if (respJson?.route_geometry && Array.isArray(respJson.route_geometry) && respJson.route_geometry.length >= 2) {
          const pts = normalizeRoutePoints(respJson.route_geometry);
          if (pts.length >= 2) {
            setRoadRoute(pts);
            setRouteSource(respJson.route_source || 'osrm');
            setRouteError(null);
            latestRouteGeometryRef.current = pts;
          }
        } else {
          lastRouteFetchTimeRef.current = 0; // force fresh OSRM fetch from live origin
        }
        if (respJson?.distance_km || respJson?.eta) {
          setRouteInfo(prev => ({
            ...prev,
            totalDistanceKm: respJson.total_distance_km ?? respJson.distance_km ?? prev.totalDistanceKm,
            totalDistanceMeters: respJson.total_distance_meters ?? respJson.distance_meters ?? prev.totalDistanceMeters,
            distanceKm: respJson.distance_km ?? prev.distanceKm,
            distanceMeters: respJson.distance_meters ?? prev.distanceMeters,
            etaMins: respJson.eta ?? prev.etaMins,
            etaSeconds: respJson.eta_seconds ?? prev.etaSeconds
          }));
        }
        setStatus('en_route_to_patient');
        setIsFollowing(false);
        setFitTrigger(n => n + 1);
      } else {
        setAssignment(null);
        setRoadRoute([]);
        latestRouteGeometryRef.current = null;
        setStatus('idle');
      }
    } catch (e) {
      console.error(e);
    }
  };

  const updateStatus = async (newStatus) => {
    try {
      if (sirenRef.current) {
        sirenRef.current.stop();
      }
      setIsAlarmSounding(false);

      if (socket && assignment) {
        socket.emit('driver_status_update', {
          ambulance_id: ambulanceId,
          emergency_id: assignment.emergency_id,
          status: newStatus
        });
      }

      await fetch(`${API_BASE_URL}/api/ambulance/${ambulanceId}/status`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status: newStatus, emergency_id: assignment?.emergency_id })
      });

      if (newStatus === 'en_route_to_hospital') {
        setRoadRoute([]);
        latestRouteGeometryRef.current = null;
        lastRouteFetchTimeRef.current = 0;
        setFitTrigger(n => n + 1);
      }
      setStatus(newStatus);
      setIsFollowing(false);
      if (newStatus === 'arrived_at_hospital') {
        setTimeout(() => {
          setAssignment(null);
          setRoadRoute([]);
          latestRouteGeometryRef.current = null;
          setStatus('idle');
        }, 4000);
      }
    } catch (e) {
      console.error(e);
    }
  };

  // Step movement on desktop/simulator for testing (only when ?debug=true)
  const stepTowardsTarget = () => {
    if (!assignment || !myLocation) return;
    const target = status === 'en_route_to_patient' ? assignment.patient_location : assignment.hospital?.location;
    if (!target) return;

    const latDiff = target.lat - myLocation.lat;
    const lngDiff = target.lng - myLocation.lng;
    const distTotal = Math.sqrt(latDiff * latDiff + lngDiff * lngDiff);
    if (distTotal < 0.0006) {
      if (status === 'en_route_to_patient') updateStatus('en_route_to_hospital');
      else updateStatus('arrived_at_hospital');
      return;
    }
    const stepRatio = Math.min(0.2, 0.0025 / distTotal);
    const newLoc = {
      lat: Number((myLocation.lat + latDiff * stepRatio).toFixed(6)),
      lng: Number((myLocation.lng + lngDiff * stepRatio).toFixed(6))
    };
    setMyLocation(newLoc);
    setLiveGps(prev => prev ? { ...prev, lat: newLoc.lat, lng: newLoc.lng } : { lat: newLoc.lat, lng: newLoc.lng, heading: 90, speed: 35 });
    setLastGpsTime(new Date().toISOString());
    lastGpsEpochRef.current = Date.now();
    setSecondsSinceGps(0);
    if (socket) {
      const payload = {
        role: 'driver',
        ambulanceId,
        ambulance_id: ambulanceId,
        emergencyId: assignment.emergency_id,
        emergency_id: assignment.emergency_id,
        tripId: assignment.trip_id || `trip_${assignment.emergency_id}`,
        trackingToken: assignment.tracking_token || assignment.trackingToken,
        latitude: newLoc.lat,
        longitude: newLoc.lng,
        lat: newLoc.lat,
        lng: newLoc.lng,
        location: newLoc,
        accuracy: 4.0,
        heading: 90,
        speed: 35.0,
        speed_unit: 'kmh',
        timestamp: new Date().toISOString(),
        status
      };
      socket.emit('ambulance:location:update', payload);
      socket.emit('update_location', payload);
    }
  };

  const handleRecenter = () => {
    setIsFollowing(true);
    if (mapInstanceRef.current && activeOrigin) {
      mapInstanceRef.current.panTo([activeOrigin.lat, activeOrigin.lng], {
        animate: true,
        duration: 0.6
      });
    }
  };

  const handleFitFullRoute = () => {
    setIsFollowing(false);
    setFitTrigger(n => n + 1);
  };

  const formatDriverCountdown = () => {
    if (status === 'arrived_at_hospital') return 'Arrived';
    const eta = routeInfo.etaMins ?? assignment?.eta;
    return formatReadableEta(eta);
  };

  const formatDistance = () => {
    if (routeInfo.distanceKm !== null && routeInfo.distanceKm !== undefined) {
      return formatDistanceDisplay(routeInfo.distanceKm, routeInfo.distanceMeters);
    }
    if (assignment?.distance || assignment?.distance_km) {
      return formatDistanceDisplay(assignment.distance ?? assignment.distance_km, assignment.distance_meters);
    }
    return 'Calculating...';
  };

  const formatTotalDistance = () => {
    const totKm = routeInfo.totalDistanceKm ?? routeInfo.distanceKm ?? assignment?.total_distance_km ?? assignment?.distance;
    const totM = routeInfo.totalDistanceMeters ?? routeInfo.distanceMeters ?? assignment?.total_distance_meters;
    return formatDistanceDisplay(totKm, totM);
  };

  const renderStatusBadge = () => {
    switch (status) {
      case 'idle': return <span style={{ background: '#e8f5e9', color: '#2e7d32', padding: '6px 16px', borderRadius: 20, fontSize: 13, fontWeight: 'bold' }}>🟢 Available</span>;
      case 'assigned': return <span style={{ background: '#fff3e0', color: '#ef6c00', padding: '6px 16px', borderRadius: 20, fontSize: 13, fontWeight: 'bold' }}>⚡ New Job</span>;
      default: return <span style={{ background: '#e3f2fd', color: '#1565c0', padding: '6px 16px', borderRadius: 20, fontSize: 13, fontWeight: 'bold' }}>🚨 En Route</span>;
    }
  };

  if (!isLoggedIn) {
    return (
      <div style={{ padding: 40, fontFamily: "'Segoe UI', Tahoma, Geneva, Verdana, sans-serif", background: '#f5f5f7', color: '#333', minHeight: '100vh', display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center' }}>
        <h1 style={{ fontSize: '2.5rem', marginBottom: '10px', color: '#d32f2f' }}>Emergency App</h1>
        <h2 style={{ fontSize: '1.4rem', fontWeight: 400, color: '#666', marginBottom: '35px' }}>Driver Portal</h2>
        
        <div style={{ background: 'white', padding: '40px', borderRadius: '16px', width: '100%', maxWidth: '440px', boxShadow: '0 10px 30px rgba(0,0,0,0.08)', textAlign: 'center', boxSizing: 'border-box' }}>
          <label style={{ display: 'block', marginBottom: '10px', color: '#666', fontWeight: 'bold', fontSize: '0.95rem' }}>Select Assigned Vehicle Unit:</label>
          <select 
            value={ambulanceId} 
            onChange={(e) => setAmbulanceId(e.target.value)}
            style={{ width: '100%', padding: '14px', fontSize: 16, marginBottom: 28, background: '#f9f9f9', color: '#d32f2f', border: '1px solid #e0e0e0', borderRadius: '10px', fontWeight: 'bold' }}
          >
            {FLEET_UNITS.map(u => (
              <option key={u.id} value={u.id}>{u.alias} — {u.label}</option>
            ))}
          </select>
          <button 
            onClick={() => {
              setIsLoggedIn(true);
              acquireHardwareGps();
            }} 
            style={{ width: '100%', padding: '16px', fontSize: 18, background: '#d32f2f', color: 'white', border: 'none', borderRadius: '10px', cursor: 'pointer', fontWeight: 'bold', boxShadow: '0 4px 14px rgba(211, 47, 47, 0.3)' }}
          >
            Start Shift
          </button>
        </div>
      </div>
    );
  }

  const activeDestination = status === 'en_route_to_patient' ? assignment?.patient_location : assignment?.hospital?.location;

  return (
    <div style={{ fontFamily: "'Segoe UI', Tahoma, Geneva, Verdana, sans-serif", minHeight: '100vh', display: 'flex', flexDirection: 'column', background: '#f8fafc', color: '#1e293b' }}>
      
      {/* Top Navbar */}
      <div style={{ padding: '14px 24px', background: 'white', borderBottom: '1px solid #e2e8f0', display: 'flex', justifyContent: 'space-between', alignItems: 'center', boxShadow: '0 2px 10px rgba(0,0,0,0.04)', position: 'sticky', top: 0, zIndex: 1000, flexWrap: 'wrap', gap: '10px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
          <span style={{ fontSize: '1.6rem' }}>🚑</span>
          <div>
            <span style={{ fontSize: '0.72rem', color: '#64748b', textTransform: 'uppercase', letterSpacing: '0.5px', fontWeight: 'bold' }}>Vehicle Unit</span>
            <div style={{ fontSize: '1.2rem', color: '#d32f2f', fontWeight: 'bold' }}>{formatAmbulanceAlias(ambulanceId)}</div>
          </div>
        </div>

        {/* Live GPS Telemetry Pill */}
        <div style={{
          display: 'flex',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: '10px',
          background: '#0f172a',
          color: 'white',
          padding: '6px 14px',
          borderRadius: '20px',
          fontSize: '0.8rem',
          fontFamily: 'monospace',
          boxShadow: '0 2px 8px rgba(0,0,0,0.15)'
        }}>
          <span style={{
            width: '8px',
            height: '8px',
            borderRadius: '50%',
            backgroundColor: trackingStatus === 'live' ? '#22c55e' : (trackingStatus === 'permission_denied' ? '#ef4444' : '#eab308'),
            boxShadow: isPinging ? '0 0 10px #22c55e' : 'none',
            transform: isPinging ? 'scale(1.4)' : 'scale(1.0)',
            transition: 'all 0.2s ease',
            display: 'inline-block'
          }}></span>
          <span>
            {trackingStatus === 'permission_denied'
              ? 'GPS DENIED'
              : (activeOrigin ? `${activeOrigin.lat.toFixed(4)}, ${activeOrigin.lng.toFixed(4)}` : 'Locking GPS...')}
          </span>
          <span>| Acc: ±{telemetry.accuracy ?? '—'}m</span>
          <span>| {telemetry.speed ?? 0} km/h</span>
          <span style={{ color: socketStatus === 'connected' ? '#4ade80' : '#fbbf24' }}>
            | {socketStatus === 'connected' ? 'Socket Live' : 'Reconnecting'}
          </span>
          <span>| {lastGpsTime ? `${secondsSinceGps}s ago` : 'Waiting'}</span>
          <span style={{ color: '#38bdf8' }}>#{packetCount}</span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '14px' }}>
          {renderStatusBadge()}
          <button 
            onClick={() => setIsLoggedIn(false)} 
            style={{ padding: '6px 14px', background: '#f1f5f9', color: '#475569', border: '1px solid #cbd5e1', borderRadius: '8px', cursor: 'pointer', fontWeight: 'bold', fontSize: 13 }}
          >
            End Shift
          </button>
        </div>
      </div>

      <div style={{ padding: '20px', maxWidth: '1240px', margin: '0 auto', width: '100%', boxSizing: 'border-box', flex: 1, display: 'flex', flexDirection: 'column', gap: '18px' }}>

        {errorMessage && (
          <div style={{ background: '#fee2e2', border: '1px solid #ef4444', color: '#991b1b', padding: '12px 18px', borderRadius: '12px', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <div style={{ fontWeight: 600, fontSize: '0.9rem' }}>⚠️ {errorMessage}</div>
            <button onClick={() => startTracking()} style={{ background: '#b91c1c', color: 'white', border: 'none', padding: '6px 14px', borderRadius: '6px', cursor: 'pointer', fontWeight: 'bold', fontSize: '0.82rem' }}>Retry GPS</button>
          </div>
        )}

        {status === 'idle' && (
          <div style={{ padding: '80px 40px', flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', textAlign: 'center', background: 'white', borderRadius: '16px', border: '1px solid #e2e8f0', boxShadow: '0 4px 12px rgba(0,0,0,0.03)' }}>
            <div style={{ fontSize: '4.5rem', marginBottom: '20px' }}>📡</div>
            <h3 style={{ fontSize: '1.6rem', margin: '0 0 10px 0', color: '#1e293b' }}>
              {trackingStatus === 'live' ? 'Hardware GPS Streaming Active' : 'Acquiring Device GPS Signal...'}
            </h3>
            <p style={{ color: '#64748b', maxWidth: '420px', lineHeight: '1.6', fontSize: '1rem', margin: 0 }}>
              {activeOrigin
                ? `Your live GPS (${activeOrigin.lat.toFixed(5)}, ${activeOrigin.lng.toFixed(5)}) is synced with the dispatch router. You will receive an alert and road route immediately when assigned.`
                : 'Enable Location permissions so your real GPS coordinates can be streamed to dispatch.'}
            </p>
          </div>
        )}

        {status === 'assigned' && assignment && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
            <div style={{
              background: '#fff1f2',
              padding: 26,
              borderRadius: 16,
              boxShadow: '0 12px 30px rgba(225, 29, 72, 0.18)',
              border: '2px solid #f43f5e',
              animation: isAlarmSounding ? 'pulse 1.5s infinite' : 'none'
            }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '16px', flexWrap: 'wrap', gap: '10px' }}>
                <h1 style={{ color: '#e11d48', margin: 0, fontSize: '1.75rem', display: 'flex', alignItems: 'center', gap: '12px', fontWeight: 'bold' }}>
                  🚨 NEW EMERGENCY DISPATCH
                </h1>
                <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
                  {isAlarmSounding && (
                    <button
                      onClick={() => {
                        if (sirenRef.current) sirenRef.current.stop();
                        setIsAlarmSounding(false);
                      }}
                      style={{
                        padding: '8px 16px',
                        background: '#fee2e2',
                        color: '#b91c1c',
                        border: '1px solid #f87171',
                        borderRadius: '20px',
                        fontSize: '0.84rem',
                        fontWeight: 'bold',
                        cursor: 'pointer',
                        display: 'flex',
                        alignItems: 'center',
                        gap: '6px'
                      }}
                    >
                      🔇 Mute Siren
                    </button>
                  )}
                  <span style={{ background: '#e11d48', color: 'white', padding: '6px 14px', borderRadius: 20, fontSize: 13, fontWeight: 'bold' }}>Immediate Action</span>
                </div>
              </div>
              
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '14px', marginBottom: '18px' }}>
                <div style={{ background: 'white', padding: '16px', borderRadius: '10px', boxShadow: '0 2px 6px rgba(0,0,0,0.04)' }}>
                  <div style={{ fontSize: '0.8rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Condition & Severity</div>
                  <div style={{ fontSize: '1.15rem', fontWeight: 'bold', color: '#e11d48', marginTop: '4px' }}>{assignment.emergency_type} ({assignment.severity || 'High'})</div>
                </div>
                <div style={{ background: 'white', padding: '16px', borderRadius: '10px', boxShadow: '0 2px 6px rgba(0,0,0,0.04)' }}>
                  <div style={{ fontSize: '0.8rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Road Distance & ETA</div>
                  <div style={{ fontSize: '1.15rem', fontWeight: 'bold', color: '#059669', marginTop: '4px' }}>
                    {formatDistance()} • {formatDriverCountdown()}
                  </div>
                </div>
                <div style={{ background: 'white', padding: '16px', borderRadius: '10px', boxShadow: '0 2px 6px rgba(0,0,0,0.04)' }}>
                  <div style={{ fontSize: '0.8rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Patient Coordinates</div>
                  <div style={{ fontSize: '0.98rem', fontWeight: 'bold', color: '#0f172a', marginTop: '4px', fontFamily: 'monospace' }}>
                    {assignment.patient_location ? `${assignment.patient_location.lat.toFixed(5)}, ${assignment.patient_location.lng.toFixed(5)}` : 'Acquired'}
                  </div>
                </div>
                <div style={{ background: 'white', padding: '16px', borderRadius: '10px', boxShadow: '0 2px 6px rgba(0,0,0,0.04)' }}>
                  <div style={{ fontSize: '0.8rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Destination Hospital</div>
                  <div style={{ fontSize: '1.05rem', fontWeight: 'bold', color: '#2563eb', marginTop: '4px' }}>{assignment.hospital_name || assignment.hospital?.name}</div>
                </div>
              </div>

              {/* Dispatch Route Preview Map */}
              {assignment.patient_location && (
                <div style={{ height: '270px', borderRadius: '12px', overflow: 'hidden', border: '1px solid #fecdd3', marginBottom: '18px', position: 'relative' }}>
                  <MapContainer
                    center={activeOrigin ? [activeOrigin.lat, activeOrigin.lng] : [assignment.patient_location.lat, assignment.patient_location.lng]}
                    zoom={13}
                    style={{ height: '100%', width: '100%' }}
                  >
                    <TileLayer url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png" />
                    <RouteBoundsFitter
                      start={activeOrigin}
                      end={assignment.patient_location}
                      routePoints={roadRoute}
                      fitTrigger={fitTrigger}
                    />
                    {activeOrigin && (
                      <Marker position={[activeOrigin.lat, activeOrigin.lng]} icon={createAmbulanceIcon(liveGps?.heading ?? telemetry.heading)}>
                        <Popup>Your Ambulance ({activeOrigin.lat.toFixed(5)}, {activeOrigin.lng.toFixed(5)})</Popup>
                      </Marker>
                    )}
                    <Marker position={[assignment.patient_location.lat, assignment.patient_location.lng]} icon={patientPinIcon}>
                      <Popup>Patient Emergency Location</Popup>
                    </Marker>
                    {roadRoute.length >= 2 && (
                      <>
                        <Polyline positions={roadRoute} pathOptions={{ color: '#1a73e8', weight: 8, opacity: 0.35, lineCap: 'round', lineJoin: 'round' }} />
                        <Polyline positions={roadRoute} pathOptions={{ color: '#2563eb', weight: 5, opacity: 0.95, lineCap: 'round', lineJoin: 'round' }} />
                      </>
                    )}
                  </MapContainer>
                  {isLoadingRoute && roadRoute.length === 0 && (
                    <div style={{ position: 'absolute', top: 10, left: 10, zIndex: 900, background: 'rgba(15,23,42,0.85)', color: 'white', padding: '6px 12px', borderRadius: '16px', fontSize: '0.8rem', fontWeight: 'bold' }}>
                      🔄 Calculating driving route...
                    </div>
                  )}
                </div>
              )}

              <div style={{ display: 'flex', gap: 16 }}>
                <button 
                  onClick={() => respondToAssignment(true)}
                  style={{
                    flex: 2,
                    padding: '18px 24px',
                    fontSize: '1.25rem',
                    background: '#dc2626',
                    color: 'white',
                    border: 'none',
                    borderRadius: 14,
                    cursor: 'pointer',
                    fontWeight: 'bold',
                    boxShadow: '0 6px 20px rgba(220, 38, 38, 0.45)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    gap: '10px'
                  }}
                >
                  🚨 ACKNOWLEDGE & NAVIGATE
                </button>
                <button 
                  onClick={() => respondToAssignment(false)}
                  style={{ flex: 1, padding: 18, fontSize: 17, background: 'white', color: '#e11d48', border: '2px solid #e11d48', borderRadius: 14, cursor: 'pointer', fontWeight: 'bold' }}
                >
                  ✕ DECLINE
                </button>
              </div>
            </div>
          </div>
        )}

        {(status === 'en_route_to_patient' || status === 'en_route_to_hospital') && assignment && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '18px' }}>
            
            {/* Objective & Status Card */}
            <div style={{ padding: '20px 24px', background: 'white', borderRadius: '16px', border: '1px solid #e2e8f0', boxShadow: '0 4px 16px rgba(0,0,0,0.04)', display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center', gap: '16px' }}>
              <div>
                <div style={{ fontSize: '0.8rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Current Objective • {formatAmbulanceAlias(ambulanceId)}</div>
                <div style={{ fontSize: '1.35rem', fontWeight: 'bold', color: status === 'en_route_to_patient' ? '#2563eb' : '#059669', marginTop: '2px' }}>
                  {status === 'en_route_to_patient' ? '📍 Driving to Pick Up Patient' : `🏥 Transporting Patient to ${assignment.hospital?.name}`}
                </div>
                <div style={{ fontSize: '0.88rem', color: '#64748b', marginTop: '4px' }}>
                  Patient Condition: <strong>{assignment.emergency_type} ({assignment.severity})</strong>
                </div>
              </div>

              <div style={{ display: 'flex', gap: '12px', alignItems: 'center', flexWrap: 'wrap' }}>
                {isDebugMode && (
                  <button 
                    onClick={stepTowardsTarget}
                    title="Simulate driving 250m closer towards destination (Debug Mode Only)"
                    style={{ padding: '12px 18px', fontSize: 14, background: '#f8fafc', color: '#1e293b', border: '1px solid #cbd5e1', borderRadius: 10, cursor: 'pointer', fontWeight: 'bold' }}
                  >
                    🚗 Test Move 250m
                  </button>
                )}
                {status === 'en_route_to_patient' ? (
                  <button 
                    onClick={() => updateStatus('en_route_to_hospital')}
                    style={{ padding: '14px 24px', fontSize: 16, background: '#2563eb', color: 'white', border: 'none', borderRadius: 10, cursor: 'pointer', fontWeight: 'bold', boxShadow: '0 4px 14px rgba(37, 99, 235, 0.3)' }}
                  >
                    ✓ Confirm Patient Picked Up
                  </button>
                ) : (
                  <button 
                    onClick={() => updateStatus('arrived_at_hospital')}
                    style={{ padding: '14px 24px', fontSize: 16, background: '#059669', color: 'white', border: 'none', borderRadius: 10, cursor: 'pointer', fontWeight: 'bold', boxShadow: '0 4px 14px rgba(5, 150, 105, 0.3)' }}
                  >
                    ✓ Confirm Arrived at Hospital
                  </button>
                )}
              </div>
            </div>

            {/* ER Bay Prepared Alert */}
            {erBayNotice && erBayNotice.prepared && (
              <div style={{ background: '#ecfdf5', border: '1px solid #86efac', color: '#166534', padding: '14px 20px', borderRadius: '14px', display: 'flex', alignItems: 'center', justifyContent: 'space-between', boxShadow: '0 4px 14px rgba(22, 163, 74, 0.12)', flexWrap: 'wrap', gap: '10px' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
                  <span style={{ fontSize: '1.6rem' }}>🏥</span>
                  <div>
                    <div style={{ fontWeight: 'bold', fontSize: '1.05rem' }}>ER Intake Prepared: {erBayNotice.bay}</div>
                    <div style={{ fontSize: '0.85rem', color: '#14532d', marginTop: '2px' }}>{erBayNotice.notes || 'Emergency room team standing by for arrival.'}</div>
                  </div>
                </div>
                <span style={{ background: '#16a34a', color: 'white', padding: '4px 12px', borderRadius: '12px', fontSize: '0.8rem', fontWeight: 'bold' }}>Ready</span>
              </div>
            )}

            {/* Live Navigation Telemetry & Route Metrics Grid */}
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(175px, 1fr))', gap: '12px' }}>
              <div style={{ background: 'white', padding: '14px 16px', borderRadius: '14px', border: '1px solid #e2e8f0', borderLeft: '4px solid #2563eb', boxShadow: '0 2px 6px rgba(0,0,0,0.03)' }}>
                <div style={{ fontSize: '0.73rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Road ETA</div>
                <div style={{ fontSize: '1.3rem', fontWeight: 'bold', color: '#1e40af', marginTop: '3px' }}>
                  ⏱️ {formatDriverCountdown()}
                </div>
              </div>
              <div style={{ background: 'white', padding: '14px 16px', borderRadius: '14px', border: '1px solid #e2e8f0', borderLeft: '4px solid #059669', boxShadow: '0 2px 6px rgba(0,0,0,0.03)' }}>
                <div style={{ fontSize: '0.73rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Remaining / Total</div>
                <div style={{ fontSize: '1.2rem', fontWeight: 'bold', color: '#065f46', marginTop: '3px' }}>
                  📏 {formatDistance()} <span style={{ fontSize: '0.82rem', color: '#64748b', fontWeight: 500 }}>/ {formatTotalDistance()}</span>
                </div>
              </div>
              <div style={{ background: 'white', padding: '14px 16px', borderRadius: '14px', border: '1px solid #e2e8f0', borderLeft: '4px solid #0284c7', boxShadow: '0 2px 6px rgba(0,0,0,0.03)' }}>
                <div style={{ fontSize: '0.73rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Ambulance GPS</div>
                <div style={{ fontSize: '0.92rem', fontWeight: 'bold', color: '#0f172a', marginTop: '4px', fontFamily: 'monospace' }}>
                  {activeOrigin ? `${activeOrigin.lat.toFixed(5)}, ${activeOrigin.lng.toFixed(5)}` : 'Waiting for GPS'}
                </div>
              </div>
              <div style={{ background: 'white', padding: '14px 16px', borderRadius: '14px', border: '1px solid #e2e8f0', borderLeft: '4px solid #ef4444', boxShadow: '0 2px 6px rgba(0,0,0,0.03)' }}>
                <div style={{ fontSize: '0.73rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Patient Location</div>
                <div style={{ fontSize: '0.92rem', fontWeight: 'bold', color: '#991b1b', marginTop: '4px', fontFamily: 'monospace' }}>
                  {assignment.patient_location ? `${assignment.patient_location.lat.toFixed(5)}, ${assignment.patient_location.lng.toFixed(5)}` : '—'}
                </div>
              </div>
              <div style={{ background: 'white', padding: '14px 16px', borderRadius: '14px', border: '1px solid #e2e8f0', borderLeft: '4px solid #d97706', boxShadow: '0 2px 6px rgba(0,0,0,0.03)' }}>
                <div style={{ fontSize: '0.73rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>GPS & Update Time</div>
                <div style={{ fontSize: '0.92rem', fontWeight: 'bold', color: trackingStatus === 'live' ? '#166534' : '#b45309', marginTop: '4px' }}>
                  {trackingStatus === 'live' ? '🟢 GPS Live' : `⚠️ ${trackingStatus.toUpperCase()}`} • {lastGpsTime ? new Date(lastGpsTime).toLocaleTimeString() : 'Waiting'}
                </div>
              </div>
            </div>

            {routeError && (
              <div style={{ background: '#fffbeb', border: '1px solid #f59e0b', color: '#92400e', padding: '10px 16px', borderRadius: '12px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: '0.88rem', fontWeight: 600 }}>
                <span>⚠️ {routeError}</span>
                <button
                  onClick={() => { lastRouteFetchTimeRef.current = 0; setRouteRetryNonce(n => n + 1); }}
                  style={{ background: '#d97706', color: 'white', border: 'none', padding: '5px 12px', borderRadius: '6px', cursor: 'pointer', fontWeight: 'bold', fontSize: '0.8rem' }}
                >
                  Retry Route
                </button>
              </div>
            )}

            {/* Live Navigation Map Card */}
            <div style={{ height: '520px', borderRadius: '16px', overflow: 'hidden', border: '1px solid #e2e8f0', boxShadow: '0 4px 20px rgba(0,0,0,0.06)', position: 'relative' }}>
              
              {(() => {
                const driverAmbulanceLocation = (liveGps ? { lat: liveGps.lat, lng: liveGps.lng } : null) || myLocation || assignment?.ambulance?.location;
                const activeHeading = liveGps?.heading !== undefined && liveGps?.heading !== null ? liveGps.heading : telemetry.heading;
                const activeSpeed = liveGps?.speed !== undefined && liveGps?.speed !== null ? liveGps.speed : telemetry.speed;
                return GOOGLE_MAPS_KEY && driverAmbulanceLocation && activeDestination ? (
                  <GoogleMapsNavigation
                    start={driverAmbulanceLocation}
                    end={activeDestination}
                    heading={activeHeading}
                    isFollowing={isFollowing}
                    onUserPan={() => setIsFollowing(false)}
                    onRecenter={handleRecenter}
                  />
                ) : (
                  <MapContainer 
                    ref={mapInstanceRef}
                    center={driverAmbulanceLocation ? [driverAmbulanceLocation.lat, driverAmbulanceLocation.lng] : [assignment.patient_location.lat, assignment.patient_location.lng]} 
                    zoom={13} 
                    style={{ height: '100%', width: '100%' }}
                  >
                    <TileLayer url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png" />
                    
                    <RouteBoundsFitter
                      start={driverAmbulanceLocation}
                      end={activeDestination}
                      routePoints={roadRoute}
                      fitTrigger={fitTrigger}
                      disabled={isFollowing}
                    />

                    {/* Google Maps-Style Smooth Camera Auto-Follower */}
                    <CameraFollower 
                      location={driverAmbulanceLocation} 
                      isFollowing={isFollowing} 
                      onUserPan={() => setIsFollowing(false)} 
                    />

                    {/* Rotatable Driver Ambulance Marker - Live hardware GPS strictly prioritized */}
                    {driverAmbulanceLocation && (
                      <Marker position={[driverAmbulanceLocation.lat, driverAmbulanceLocation.lng]} icon={createAmbulanceIcon(activeHeading)}>
                        <Popup>
                          <strong>Ambulance Unit ({formatAmbulanceAlias(ambulanceId)})</strong><br />
                          GPS: {driverAmbulanceLocation.lat.toFixed(5)}, {driverAmbulanceLocation.lng.toFixed(5)}<br />
                          Speed: {activeSpeed} km/h • Heading: {activeHeading}°
                        </Popup>
                      </Marker>
                    )}

                    {/* Patient Pin */}
                    {assignment.patient_location && (
                      <Marker position={[assignment.patient_location.lat, assignment.patient_location.lng]} icon={patientPinIcon}>
                        <Popup>
                          <strong>Patient Location</strong><br />
                          {assignment.patient_location.lat.toFixed(5)}, {assignment.patient_location.lng.toFixed(5)}
                        </Popup>
                      </Marker>
                    )}

                    {/* Destination Hospital Pin */}
                    {assignment.hospital?.location && (
                      <Marker position={[assignment.hospital.location.lat, assignment.hospital.location.lng]} icon={hospitalPinIcon}>
                        <Popup>
                          <strong>{assignment.hospital.name}</strong>
                        </Popup>
                      </Marker>
                    )}

                    {/* Genuine OSRM Road Route Polyline (No straight lines) */}
                    {roadRoute.length >= 2 && (
                      <>
                        <Polyline
                          positions={roadRoute}
                          pathOptions={{ color: '#1a73e8', weight: 9, opacity: 0.35, lineCap: 'round', lineJoin: 'round' }}
                        />
                        <Polyline
                          positions={roadRoute}
                          pathOptions={{ color: '#2563eb', weight: 5, opacity: 0.95, lineCap: 'round', lineJoin: 'round' }}
                        />
                      </>
                    )}
                  </MapContainer>
                );
              })()}

              {/* Route loading pill */}
              {isLoadingRoute && (
                <div style={{
                  position: 'absolute',
                  top: '14px',
                  left: '14px',
                  zIndex: 1000,
                  background: 'rgba(15, 23, 42, 0.88)',
                  color: 'white',
                  padding: '8px 14px',
                  borderRadius: '20px',
                  fontSize: '0.82rem',
                  fontWeight: 'bold'
                }}>
                  🔄 Calculating driving road route...
                </div>
              )}

              {/* Map Control Buttons */}
              <div style={{ position: 'absolute', bottom: '20px', right: '20px', zIndex: 1000, display: 'flex', gap: '10px', flexWrap: 'wrap' }}>
                <button
                  onClick={handleFitFullRoute}
                  style={{
                    background: !isFollowing ? '#0f172a' : 'white',
                    color: !isFollowing ? 'white' : '#1e293b',
                    border: '1px solid #cbd5e1',
                    borderRadius: '24px',
                    padding: '10px 16px',
                    fontWeight: 'bold',
                    fontSize: '0.85rem',
                    cursor: 'pointer',
                    boxShadow: '0 4px 12px rgba(0,0,0,0.15)'
                  }}
                >
                  🗺️ Fit Full Route
                </button>
                <button 
                  onClick={handleRecenter}
                  style={{
                    background: isFollowing ? '#2563eb' : 'white',
                    color: isFollowing ? 'white' : '#2563eb',
                    border: '1px solid #2563eb',
                    borderRadius: '24px',
                    padding: '10px 18px',
                    fontWeight: 'bold',
                    fontSize: '0.85rem',
                    cursor: 'pointer',
                    boxShadow: '0 4px 14px rgba(37, 99, 235, 0.25)'
                  }}
                >
                  🎯 {isFollowing ? 'Following Vehicle' : 'Follow Vehicle'}
                </button>
              </div>
            </div>

            {/* Destination Hospital Telemetry Card */}
            {assignment.hospital && (
              <div style={{ background: 'white', padding: '18px 24px', borderRadius: '16px', border: '1px solid #e2e8f0', boxShadow: '0 2px 8px rgba(0,0,0,0.03)' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '10px', flexWrap: 'wrap', gap: '8px' }}>
                  <div>
                    <span style={{ fontSize: '0.75rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Destination Hospital Profile</span>
                    <div style={{ fontSize: '1.2rem', fontWeight: 'bold', color: '#1e293b' }}>{assignment.hospital?.name}</div>
                  </div>
                  <div style={{ fontSize: '0.82rem', background: '#f1f5f9', color: '#475569', padding: '6px 12px', borderRadius: '8px', fontWeight: 'bold' }}>
                    Available Beds: <strong style={{ color: '#16a34a' }}>{assignment.hospital?.beds_available ?? ((assignment.hospital?.icu_beds || 0) + (assignment.hospital?.general_beds || 0))}</strong> (ICU: {assignment.hospital?.icu_beds ?? '—'}, Gen: {assignment.hospital?.general_beds ?? '—'}, Vents: {assignment.hospital?.ventilators ?? '—'})
                  </div>
                </div>

                {assignment.hospital?.specialists && assignment.hospital.specialists.length > 0 && (
                  <div>
                    <div style={{ fontSize: '0.78rem', color: '#64748b', fontWeight: 'bold', textTransform: 'uppercase', marginBottom: '6px' }}>On-Duty Specialists:</div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px' }}>
                      {assignment.hospital.specialists.map((s, idx) => {
                        const name = typeof s === 'object' ? s.name : `Dr. ${String(s).toUpperCase()}`;
                        const spec = typeof s === 'object' ? s.specialty : s;
                        const specStatus = typeof s === 'object' ? s.status : 'Available';
                        if (specStatus === 'Off-Duty') return null;
                        return (
                          <span key={s.id || idx} style={{ background: '#f8fafc', border: '1px solid #cbd5e1', padding: '4px 10px', borderRadius: '6px', fontSize: '0.78rem', color: '#334155' }}>
                            👨‍⚕️ <strong>{name}</strong> ({spec})
                          </span>
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>
            )}

          </div>
        )}
        
        {status === 'arrived_at_hospital' && (
          <div style={{ padding: '70px 40px', flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', textAlign: 'center', background: 'white', borderRadius: '16px', border: '1px solid #e2e8f0', boxShadow: '0 4px 14px rgba(0,0,0,0.04)' }}>
            <div style={{ fontSize: '4.5rem', marginBottom: '20px', color: '#16a34a' }}>✅</div>
            <h2 style={{ margin: '0 0 10px 0', color: '#1e293b', fontSize: '1.8rem' }}>Mission Completed!</h2>
            <p style={{ color: '#64748b', fontSize: '1.05rem', margin: 0 }}>Patient successfully transferred to {assignment?.hospital?.name || 'the emergency department'}. Resetting unit to available...</p>
          </div>
        )}
      </div>
    </div>
  );
}
