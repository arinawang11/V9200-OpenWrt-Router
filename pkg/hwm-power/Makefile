# hwm-power OpenWrt 包 Makefile
include $(TOPDIR)/rules.mk

PKG_NAME:=hwm-power
PKG_VERSION:=1.0.0
PKG_RELEASE:=1

PKG_LICENSE:=MIT

include $(INCLUDE_DIR)/package.mk

define Package/hwm-power
  SECTION:=utils
  CATEGORY:=Utilities
  TITLE:=ZTE V9200 board power monitor (8068 BspHttpd)
  DEPENDS:=+busybox
endef

define Package/hwm-power/description
  Reads input voltage/power from the V9200 board management HTTP API
  (port 8068) and exposes it as a procd-maintained status file.
endef

define Package/hwm-power/install
	$(INSTALL_DIR) $(1)/usr/sbin $(1)/etc/init.d $(1)/etc/config
	$(INSTALL_BIN) ./files/hwm-power $(1)/usr/sbin/hwm-power
	$(INSTALL_BIN) ./files/hwm-power.init $(1)/etc/init.d/hwm-power
	$(INSTALL_CONF) ./files/hwm-power.config $(1)/etc/config/hwm-power
endef

$(eval $(call BuildPackage,hwm-power))
