package main

import (
	"encoding/json"
	"os"
	"path/filepath"
)

type Config struct {
	Mac          string `json:"mac"`
	BrokerListen string `json:"broker_listen"`
	HTTPListen   string `json:"http_listen"`
	WebDir       string `json:"web_dir"`
	SeedMap      string `json:"seed_map"`
	PointsFile   string `json:"points_file"`
	RoomContours string `json:"room_contours"`
	APIKey       string `json:"api_key"`
}

func defaultConfig() Config {
	return Config{
		BrokerListen: "127.0.0.1:8011",
		HTTPListen:   "0.0.0.0:8080",
		WebDir:       "web",
		SeedMap:      "map_seed.bin",
		PointsFile:   "points.json",
		RoomContours: "/mnt/UDISK/data/room_contours.txt",
	}
}

func loadConfig(path string) (Config, error) {
	cfg := defaultConfig()
	if path == "" {
		exe, err := os.Executable()
		if err == nil {
			path = filepath.Join(filepath.Dir(exe), "config.json")
		} else {
			path = "config.json"
		}
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return cfg, err
	}
	if err := json.Unmarshal(b, &cfg); err != nil {
		return cfg, err
	}
	base := filepath.Dir(path)
	resolve := func(p string) string {
		if p == "" || filepath.IsAbs(p) {
			return p
		}
		return filepath.Join(base, p)
	}
	cfg.WebDir = resolve(cfg.WebDir)
	cfg.SeedMap = resolve(cfg.SeedMap)
	cfg.RoomContours = resolve(cfg.RoomContours)
	cfg.PointsFile = resolve(cfg.PointsFile)
	return cfg, nil
}
