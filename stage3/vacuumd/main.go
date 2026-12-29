package main

import (
	"flag"
	"log"
	"net/http"
	"os"
	"time"
)

func main() {
	cfgPath := flag.String("config", "", "path to config.json")
	flag.Parse()
	logger := log.New(os.Stdout, "", log.LstdFlags)

	cfg, err := loadConfig(*cfgPath)
	if err != nil {
		logger.Fatalf("config: %v", err)
	}
	if cfg.Mac == "" {
		logger.Fatalf("config: mac is required")
	}
	broker := NewBroker(cfg.BrokerListen, logger)
	if err := broker.Start(); err != nil {
		logger.Fatalf("broker listen %s: %v", cfg.BrokerListen, err)
	}
	panel := NewPanel(cfg, broker, logger)

	// app-online keepalive so the robot streams MAP_/state while moving
	go func() {
		payload := appOnlinePayload(cfg.Mac)
		n := 0
		for {
			broker.Publish(panel.appOnlineTopic(), payload)
			n++
			if n%12 == 1 {
				logger.Printf("[keepalive] app-online sent x%d", n)
			}
			time.Sleep(5 * time.Second)
		}
	}()

	mux := http.NewServeMux()
	mux.HandleFunc("/", panel.handleIndex)
	mux.HandleFunc("/assets/", func(w http.ResponseWriter, r *http.Request) { panel.handleAsset(w, r, "/assets/") })
	mux.HandleFunc("/vendor/", panel.handleVendor)
	mux.HandleFunc("/state", panel.handleState)
	mux.HandleFunc("/cmd", panel.handleCmd)
	mux.HandleFunc("/ws", panel.handleWS)
	mux.HandleFunc("/points", func(w http.ResponseWriter, r *http.Request) {
		writeJSON(w, 200, map[string]any{"ok": true, "points": panel.points.List()})
	})

	// Agent API v1
	mux.HandleFunc("/api/openapi.json", panel.apiOpenAPI)
	mux.HandleFunc("/api/v1/status", panel.apiWrap(panel.apiStatus))
	mux.HandleFunc("/api/v1/rooms", panel.apiWrap(panel.apiRooms))
	mux.HandleFunc("/api/v1/clean", panel.apiWrap(panel.apiClean))
	mux.HandleFunc("/api/v1/squares", panel.apiWrap(panel.handleSquareClean))
	mux.HandleFunc("/api/v1/pause", panel.apiWrap(func(w http.ResponseWriter, r *http.Request) { panel.apiSimpleBase(w, r, 1, 1) }))
	mux.HandleFunc("/api/v1/stop", panel.apiWrap(func(w http.ResponseWriter, r *http.Request) { panel.apiSimpleBase(w, r, 1, 0) }))
	mux.HandleFunc("/api/v1/dock", panel.apiWrap(func(w http.ResponseWriter, r *http.Request) { panel.apiSimpleBase(w, r, 2, 2) }))
	mux.HandleFunc("/api/v1/fan", panel.apiWrap(panel.apiFan))
	mux.HandleFunc("/api/v1/tank", panel.apiWrap(panel.apiTank))
	mux.HandleFunc("/api/v1/points", panel.apiWrap(panel.apiPoints))
	mux.HandleFunc("/api/v1/points/", panel.apiWrap(panel.apiPointAction))

	logger.Printf("vacuumd starting: broker=%s http=%s web=%s", cfg.BrokerListen, cfg.HTTPListen, cfg.WebDir)
	srv := &http.Server{Addr: cfg.HTTPListen, Handler: mux}
	if err := srv.ListenAndServe(); err != nil {
		logger.Fatalf("http: %v", err)
	}
}
