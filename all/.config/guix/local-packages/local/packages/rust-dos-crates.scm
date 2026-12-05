;; rust-dos crate sources (crates.io lockfile import)

;; rust-dos is a Cargo workspace (edition 2024, members =crates/*=) whose
;; dependency closure is far too large to inline in a hand-written package
;; file.  Guix 1.5.0's crate importer has a lockfile mode —
;; =guix import crate -f Cargo.lock <name>= — which turns the checksums in a
;; pinned checkout's =Cargo.lock= into =crate-source= origins, fetching each
;; crate's metadata from crates.io.  rust-dos itself is not published on
;; crates.io (a bare =guix import crate rust-dos@1.9.3= fails with "failed to
;; download meta-data"), so both lockfiles of the pinned commit were imported:

;; - root =Cargo.lock= (the native =rust-dos= program and the =crates/*=
;;   workspace members) → entry =rust-dos=
;; - =libretro/Cargo.lock= (the libretro core's own workspace) → entry
;;   =rust-dos-libretro=

;; The union of both lockfiles is defined in the tangled module below; each
;; package picks its own entry with =(cargo-inputs '<crate> #:module '(local
;; packages rust-dos-crates))=, the same lookup shape Guix 1.5.0's own
;; =gnu/packages/rust-crates.scm= uses.  Regenerate on a version bump with:

;; : guix import crate -f <mirror>/Cargo.lock          rust-dos@<version>
;; : guix import crate -f <mirror>/libretro/Cargo.lock  rust-dos-libretro@<version>


;; [[file:../../../../../../package-guix-habitat-rust-dos.org::*rust-dos crate sources (crates.io lockfile import)][rust-dos crate sources (crates.io lockfile import):1]]
;;; Local Guix package — rust-dos crate sources (crates.io lockfile import)
;;; Generated 2026-11-26 on kikin-kushi, Guix 1.5.0, from the pinned git
;;; checkout 07a47546233db3f2ec86c679b6494e1953c9cb03 (v1.9.3) mirror at
;;; HelmCortex/NEXUS/git/rust-dos (read-only):
;;;   guix import crate -f <mirror>/Cargo.lock          rust-dos@1.9.3
;;;   guix import crate -f <mirror>/libretro/Cargo.lock  rust-dos-libretro@1.9.3
;;; rust-dos itself is not published on crates.io (its own lookup fails), so
;;; the -f/--lockfile mode was used: every hash below comes from the
;;; Cargo.lock checksums, fetched from crates.io per crate.  The union of both
;;; lockfiles is defined here; each consumer looks up its own entry:
;;;   (cargo-inputs 'rust-dos          #:module '(local packages rust-dos-crates))
;;;   (cargo-inputs 'rust-dos-libretro #:module '(local packages rust-dos-crates))
;;; Managed by `guix import crate -f` — do NOT add definitions manually.

(define-module (local packages rust-dos-crates)
  #:use-module (guix build-system cargo)
  #:export (lookup-cargo-inputs))

(define rust-ab-glyph-rasterizer-0.1.10
  (crate-source "ab_glyph_rasterizer" "0.1.10"
                "065n6bj7kqk6f12336lm87fqmvf4lxg7rkg2j56nix228jmgnvrn"))

(define rust-adler2-2.0.1
  (crate-source "adler2" "2.0.1"
                "1ymy18s9hs7ya1pjc9864l30wk8p2qfqdi7mhhcc5nfakxbij09j"))

(define rust-aho-corasick-1.1.5
  (crate-source "aho-corasick" "1.1.5"
                "1fhjkp2nbs7gg4y1b68hpc8028rpax8aiscfh9b60q78m4pn90n9"))

(define rust-alloc-no-stdlib-2.0.4
  (crate-source "alloc-no-stdlib" "2.0.4"
                "1cy6r2sfv5y5cigv86vms7n5nlwhx1rbyxwcraqnmm1rxiib2yyc"))

(define rust-alloc-stdlib-0.2.4
  (crate-source "alloc-stdlib" "0.2.4"
                "159iyap790nflvdhl1gbkxp9l5w4x7qp5ybg01wx490jx4cs0xhf"))

(define rust-alloca-0.4.0
  (crate-source "alloca" "0.4.0"
                "1x6p4387rz6j7h342kp3b7bgvqzyl9mibf959pkfk9xflrgd19z5"))

(define rust-alsa-0.11.0
  (crate-source "alsa" "0.11.0"
                "0pdx9k0766lfwnflia3vaxl89rfjc4v3riym5jl71mnwkq24fac1"))

(define rust-alsa-sys-0.4.0
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "alsa-sys" "0.4.0"
                "010yyg1wp3dijm6574s3m0r23azab1scxv7b0zvd6p96b846jxdd"))

(define rust-android-build-0.1.4
  (crate-source "android-build" "0.1.4"
                "1draxp3bf45k3jafvabgjc84ghhgmz5fmqngq71rgl1aml29kz7r"))

(define rust-android-system-properties-0.1.5
  (crate-source "android_system_properties" "0.1.5"
                "04b3wrz12837j7mdczqd95b732gw5q7q66cv4yn4646lvccp57l1"))

(define rust-anes-0.1.6
  (crate-source "anes" "0.1.6"
                "16bj1ww1xkwzbckk32j2pnbn5vk6wgsl3q4p3j9551xbcarwnijb"))

(define rust-anstream-1.0.0
  (crate-source "anstream" "1.0.0"
                "13d2bj0xfg012s4rmq44zc8zgy1q8k9yp7yhvfnarscnmwpj2jl2"))

(define rust-anstyle-1.0.14
  (crate-source "anstyle" "1.0.14"
                "0030szmgj51fxkic1hpakxxgappxzwm6m154a3gfml83lq63l2wl"))

(define rust-anstyle-parse-1.0.0
  (crate-source "anstyle-parse" "1.0.0"
                "03hkv2690s0crssbnmfkr76kw1k7ah2i6s5amdy9yca2n8w7zkjj"))

(define rust-anstyle-query-1.1.5
  (crate-source "anstyle-query" "1.1.5"
                "1p6shfpnbghs6jsa0vnqd8bb8gd7pjd0jr7w0j8jikakzmr8zi20"))

(define rust-anstyle-wincon-3.0.11
  (crate-source "anstyle-wincon" "3.0.11"
                "0zblannm70sk3xny337mz7c6d8q8i24vhbqi42ld8v7q1wjnl7i9"))

(define rust-arrayvec-0.7.8
  (crate-source "arrayvec" "0.7.8"
                "0mmd8lrijbvg1qp4c5zis5dq41a3mjv2rb6bxkyj9kwaw2k6gyyk"))

(define rust-ash-0.38.0+1.3.281
  (crate-source "ash" "0.38.0+1.3.281"
                "0vx4yf689v1rc680jvy8bnysx5sgd8f33wnp2vqaizh0v0v4kd0b"))

(define rust-atomic-waker-1.1.2
  (crate-source "atomic-waker" "1.1.2"
                "1h5av1lw56m0jf0fd3bchxq8a30xv0b4wv8s4zkp4s0i7mfvs18m"))

(define rust-autocfg-1.5.0
  (crate-source "autocfg" "1.5.0"
                "1s77f98id9l4af4alklmzq46f21c980v13z2r1pcxx6bqgw0d1n0"))

(define rust-axum-0.8.9
  (crate-source "axum" "0.8.9"
                "146df5x8dhczm1sp939gr3839220wl6rxc1k65bzc450z72ridii"))

(define rust-axum-core-0.5.6
  (crate-source "axum-core" "0.5.6"
                "1lcjhxysnbc64rh21ag9m9fpiryd1iwcdh9mwxz1yadiswqqziq8"))

(define rust-base64-0.22.1
  (crate-source "base64" "0.22.1"
                "1imqzgh7bxcikp5vx3shqvw9j09g9ly0xr0jma0q66i52r7jbcvj"))

(define rust-base64-0.23.1
  (crate-source "base64" "0.23.1"
                "19cdw4vh3d8qndbxjmbf6ddvmpicyddg704b4fjxjlchz7ncs1xc"))

(define rust-bitflags-1.3.2
  (crate-source "bitflags" "1.3.2"
                "12ki6w8gn1ldq7yz9y680llwk5gmrhrzszaa17g1sbrw2r2qvwxy"))

(define rust-bitflags-2.13.2
  (crate-source "bitflags" "2.13.2"
                "01hbgjwvid66850fzi76mvn5f2bqycx6sf165ng1kfjqq9bl1v9x"))

(define rust-bitreader-0.3.11
  (crate-source "bitreader" "0.3.11"
                "0rn010p46g7fv08la915yq4q1vjfpgz8baf3bdv6rmb3w6qmjrc8"))

(define rust-block-buffer-0.10.4
  (crate-source "block-buffer" "0.10.4"
                "0w9sa2ypmrsqqvc20nhwr75wbb5cjr4kkyhpjm1z1lv2kdicfy1h"))

(define rust-block-buffer-0.12.1
  (crate-source "block-buffer" "0.12.1"
                "1ak0cvmxz3yifqmzv6aba9606brsz7d5g3piv5xdcvjsx7dwgxnj"))

(define rust-block2-0.6.2
  (crate-source "block2" "0.6.2"
                "1xcfllzx6c3jc554nmb5qy6xmlkl6l6j5ib4wd11800n0n3rvsyd"))

(define rust-brotli-8.0.4
  (crate-source "brotli" "8.0.4"
                "1cv6f4hdivllg34slvbwy645p1zidbxwpp1vh8jiwyha0sn1mjaw"))

(define rust-brotli-decompressor-5.0.3
  (crate-source "brotli-decompressor" "5.0.3"
                "10rm4pyqnznh192nzsjl4dh6bjgzglsadcl676y6f6gy2nnaqcis"))

(define rust-bumpalo-3.19.1
  (crate-source "bumpalo" "3.19.1"
                "044555i277xcinmqs7nnv8n5y4fqfi4l4lp1mp3i30vsidrxrnax"))

(define rust-bytemuck-1.25.2
  (crate-source "bytemuck" "1.25.2"
                "15rp2m7j7kq22s76cbjwmrkd5r8lvacnm0mnrj013cnzka22x0wm"))

(define rust-bytemuck-derive-1.12.1
  (crate-source "bytemuck_derive" "1.12.1"
                "17379imphax0d85jzkc50acw746mw89hjbrxqxlw1wmnhxjqj7va"))

(define rust-byteorder-1.5.0
  (crate-source "byteorder" "1.5.0"
                "0jzncxyf404mwqdbspihyzpkndfgda450l0893pz5xj685cg5l0z"))

(define rust-byteorder-lite-0.1.0
  (crate-source "byteorder-lite" "0.1.0"
                "15alafmz4b9az56z6x7glcbcb6a8bfgyd109qc3bvx07zx4fj7wg"))

(define rust-bytes-1.12.1
  (crate-source "bytes" "1.12.1"
                "017z19dpg4f942h051m7bpnzcgng042hhcpd7bmg7bjjqd42lrgw"))

(define rust-bzip2-0.6.1
  (crate-source "bzip2" "0.6.1"
                "0v1lgjxy944fdvsl97wmqs7f288crv7xddalk6y82jpk4jn3z9gk"))

(define rust-cast-0.3.0
  (crate-source "cast" "0.3.0"
                "1dbyngbyz2qkk0jn2sxil8vrz3rnpcj142y184p9l4nbl9radcip"))

(define rust-cc-1.2.50
  (crate-source "cc" "1.2.50"
                "0g1q2k30bwnym5hlhk2y3k08hhrklgn68gr61b63f73s49ixal4z"))

(define rust-cesu8-1.1.0
  (crate-source "cesu8" "1.1.0"
                "0g6q58wa7khxrxcxgnqyi9s1z2cjywwwd3hzr5c55wskhx6s0hvd"))

(define rust-cfb-0.16.0
  (crate-source "cfb" "0.16.0"
                "0ky9wbvdafz82w69gbqq0lxn6g34imbd2s01qvndpfgj1s8rpwpy"))

(define rust-cfg-if-1.0.4
  (crate-source "cfg-if" "1.0.4"
                "008q28ajc546z5p2hcwdnckmg0hia7rnx52fni04bwqkzyrghc4k"))

(define rust-cfg-aliases-0.2.2
  (crate-source "cfg_aliases" "0.2.2"
                "09rm3dv28gbsal7w6q76lg2nfyn8wp789ska9b8vr1w750xfhygh"))

(define rust-chd-0.4.0
  (crate-source "chd" "0.4.0"
                "14r5335zs1qfqi804gn0k9swdi7i0sf4wrmsjr154ml7g9fy01x6"))

(define rust-chrono-0.4.45
  (crate-source "chrono" "0.4.45"
                "09rkcgk6is2sdhqs9142zv8xqnj8ryx8m9hknllqwyv9wxi9x9qs"))

(define rust-ciborium-0.2.2
  (crate-source "ciborium" "0.2.2"
                "03hgfw4674im1pdqblcp77m7rc8x2v828si5570ga5q9dzyrzrj2"))

(define rust-ciborium-io-0.2.2
  (crate-source "ciborium-io" "0.2.2"
                "0my7s5g24hvp1rs1zd1cxapz94inrvqpdf1rslrvxj8618gfmbq5"))

(define rust-ciborium-ll-0.2.2
  (crate-source "ciborium-ll" "0.2.2"
                "1n8g4j5rwkfs3rzfi6g1p7ngmz6m5yxsksryzf5k72ll7mjknrjp"))

(define rust-clap-4.6.7
  (crate-source "clap" "4.6.7"
                "0il98y2rfw75984ck59znd4n592p07bxz8yy3a9blddb02rpd25a"))

(define rust-clap-builder-4.6.7
  (crate-source "clap_builder" "4.6.7"
                "0kbhai5rv1vj9r4np52g2b9fmhvy3y82digs9v40c57bgbxrf1zc"))

(define rust-clap-derive-4.6.7
  (crate-source "clap_derive" "4.6.7"
                "1q36bgbkfb9rdz7jcvd0ffv0wwlyw0lg3z6iwdcybm0mjjvm3izr"))

(define rust-clap-lex-1.1.1
  (crate-source "clap_lex" "1.1.1"
                "11k4m4ngn39iz39lnq6nn6kyxzp62mnm1d86qfad3q0vlk33n4qw"))

(define rust-claxon-0.4.3
  (crate-source "claxon" "0.4.3"
                "1206mxvw833ysg10029apcsjjwly8zmsvksgza5cm7ma4ikzbysb"))

(define rust-cmov-0.5.4
  (crate-source "cmov" "0.5.4"
                "0yh22sqdvcdrfbhvnja4kaq5dyklpb4s70w5r6rplfdw4jna17hc"))

(define rust-color-0.3.3
  (crate-source "color" "0.3.3"
                "1kwkg01x234a3b4a1mdkw2q57cqa2xym2v6p0hcjp68ngbmwbirf"))

(define rust-color-quant-1.1.0
  (crate-source "color_quant" "1.1.0"
                "12q1n427h2bbmmm1mnglr57jaz2dj9apk0plcxw7nwqiai7qjyrx"))

(define rust-colorchoice-1.0.4
  (crate-source "colorchoice" "1.0.4"
                "0x8ymkz1xr77rcj1cfanhf416pc4v681gmkc9dzb3jqja7f62nxh"))

(define rust-combine-4.6.8
  (crate-source "combine" "4.6.8"
                "0ppwzwdmszpan9ybx1myc6ldg5zih2sazf9idckdxrh9gn9j1hyg"))

(define rust-const-oid-0.10.2
  (crate-source "const-oid" "0.10.2"
                "0p7m286mp8aai4sa72g7ji6qm0d4ns8wg4i4b2hj9p9615zm3vx6"))

(define rust-core-foundation-0.10.1
  (crate-source "core-foundation" "0.10.1"
                "1xjns6dqf36rni2x9f47b65grxwdm20kwdg9lhmzdrrkwadcv9mj"))

(define rust-core-foundation-sys-0.8.7
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "core-foundation-sys" "0.8.7"
                "12w8j73lazxmr1z0h98hf3z623kl8ms7g07jch7n4p8f9nwlhdkp"))

(define rust-coremidi-0.9.2
  (crate-source "coremidi" "0.9.2"
                "0nsrs9m2n4p8y457a08dj5fcf8m5sfjsa80kry095wfs5y1dwzm5"))

(define rust-coremidi-sys-3.2.1
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "coremidi-sys" "3.2.1"
                "0si5gsplvsbvflpixzd1y74fya74zy1i6niw449gga59xwn8qaqs"))

(define rust-cpufeatures-0.2.17
  (crate-source "cpufeatures" "0.2.17"
                "10023dnnaghhdl70xcds12fsx2b966sxbxjq5sxs49mvxqw5ivar"))

(define rust-cpufeatures-0.3.1
  (crate-source "cpufeatures" "0.3.1"
                "0rkm1l35jy1z1yfg723fddsxc7vr0gc1hhfvc138hnqiwc58p8jw"))

(define rust-crc-3.4.0
  (crate-source "crc" "3.4.0"
                "03dsq5qsv86m35ikg84l80d00wnkjm8q4pjxgac0vaqjrnhs5f2y"))

(define rust-crc-catalog-2.5.0
  (crate-source "crc-catalog" "2.5.0"
                "0lq8dl60g457za8la86pak6i7ydxanm2lrpkqh5kyjkbz7m9hxi1"))

(define rust-crc32fast-1.5.3
  (crate-source "crc32fast" "1.5.3"
                "0m907hccpnpmr4x87ggcq8n5zd3w1d5sqs07q81dqp848kl0d88b"))

(define rust-criterion-0.8.2
  (crate-source "criterion" "0.8.2"
                "1wwq9pfildrkqgb5pq3mwmv297kvvsizkx7m6sjzk4i4mar4c04m"))

(define rust-criterion-plot-0.8.2
  (crate-source "criterion-plot" "0.8.2"
                "1si9mrnzgs0123mr6d5pmhxq29rxph2q6pbvwjal6mav9wphmn6q"))

(define rust-crunchy-0.2.4
  (crate-source "crunchy" "0.2.4"
                "1mbp5navim2qr3x48lyvadqblcxc1dm0lqr0swrkkwy2qblvw3s6"))

(define rust-crypto-common-0.1.7
  (crate-source "crypto-common" "0.1.7"
                "02nn2rhfy7kvdkdjl457q2z0mklcvj9h662xrq6dzhfialh2kj3q"))

(define rust-crypto-common-0.2.2
  (crate-source "crypto-common" "0.2.2"
                "0lql5wjlrjkd3r0w32rwbgqfmgg84ms3h65ldnlckmkc3nb4qvnf"))

(define rust-ctutils-0.4.2
  (crate-source "ctutils" "0.4.2"
                "17m2s9jv7i780k26cq2fcyslg0pakv9plwdrmygdwha1hfiiambx"))

(define rust-data-encoding-2.11.1
  (crate-source "data-encoding" "2.11.1"
                "01hzn6jwv19320gvk85vvvay5ljhx12srvicz292fvpl3mas90s5"))

(define rust-defmt-1.1.1
  (crate-source "defmt" "1.1.1"
                "1lc8xlfj700xqjmvp7n9hhc1czgpaqkq960iqw6d5fwk9zz3p5g2"))

(define rust-defmt-macros-1.1.1
  (crate-source "defmt-macros" "1.1.1"
                "1s2zkcbaj1l306ph1n1gsfm6vzc2sah4acl1qc6pw4x2ghpcgnds"))

(define rust-defmt-parser-1.0.0
  (crate-source "defmt-parser" "1.0.0"
                "0gpfky9sssil5qfaix5wxcwiqk7snszhl5gq3vcwkrxjncs07mhh"))

(define rust-digest-0.10.7
  (crate-source "digest" "0.10.7"
                "14p2n6ih29x81akj097lvz7wi9b6b9hvls0lwrv7b6xwyy0s5ncy"))

(define rust-digest-0.11.3
  (crate-source "digest" "0.11.3"
                "1hnmhd4rkybr11292w42pz9ppzx1h49glrhqg107k4s1b2xnvpgi"))

(define rust-dirs-7.0.0
  (crate-source "dirs" "7.0.0"
                "13yd3nyg81jrqqk8vlnvdsi5dx31xqghk8sclawqjbn8ncix8mwd"))

(define rust-dirs-sys-0.5.0
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "dirs-sys" "0.5.0"
                "1aqzpgq6ampza6v012gm2dppx9k35cdycbj54808ksbys9k366p0"))

(define rust-dlopen2-0.9.0
  (crate-source "dlopen2" "0.9.0"
                "0snbiv51f3wxdb6g8d99vkddvhivvnxmsaiknv8nvfkn7lsqqxk0"))

(define rust-dynasm-5.1.0
  (crate-source "dynasm" "5.1.0"
                "0kl9dh90kg27bs3rc19v003dxwsxmmkirid2nw8immzqs9s8wdgx"))

(define rust-dynasmrt-5.1.0
  (crate-source "dynasmrt" "5.1.0"
                "05j1pjprjnjb6qwd52fh96ln9rjlpz119vm7xrgfhsimppv07zkf"))

(define rust-either-1.19.0
  (crate-source "either" "1.19.0"
                "1gjq21g0sgk5ylpj85zafcinwhh3jj91i6drhb4278vw2v17370f"))

(define rust-embed-resource-3.0.12
  (crate-source "embed-resource" "3.0.12"
                "17r4794rvg84pwqq02yalqvf85l0hjqh04pydqz6gckybrxlhs31"))

(define rust-equivalent-1.0.2
  (crate-source "equivalent" "1.0.2"
                "03swzqznragy8n0x31lqc78g2af054jwivp7lkrbrc0khz74lyl7"))

(define rust-euclid-0.22.14
  (crate-source "euclid" "0.22.14"
                "01ksjl4vb8ms89laswnjpld3z4n6c1s7qlqq0djx3imiwdjm787i"))

(define rust-extended-0.1.0
  (crate-source "extended" "0.1.0"
                "0r830ak1a9775i9yl5lljm29zbnlncw7xlfz35mhgjrz43c775mg"))

(define rust-fastrand-2.5.0
  (crate-source "fastrand" "2.5.0"
                "08q2r30y62winysimnlpbvw9kiwn0rmdlidqlmzd6z90mv764z6s"))

(define rust-fdeflate-0.3.7
  (crate-source "fdeflate" "0.3.7"
                "130ga18vyxbb5idbgi07njymdaavvk6j08yh1dfarm294ssm6s0y"))

(define rust-fearless-simd-0.7.0
  (crate-source "fearless_simd" "0.7.0"
                "04kbrsznf03lrs9d8g1m6a4xakplj703r11hmh236kj4n8ycmgpl"))

(define rust-fearless-simd-1.1.0
  (crate-source "fearless_simd" "1.1.0"
                "04c62py64czrn1027bnpia1b742fi00xyswa2jpkw4b9v2byp5ij"))

(define rust-find-msvc-tools-0.1.5
  (crate-source "find-msvc-tools" "0.1.5"
                "0i1ql02y37bc7xywkqz10kx002vpz864vc4qq88h1jam190pcc1s"))

(define rust-flate2-1.1.10
  (crate-source "flate2" "1.1.10"
                "1jvd2cl8j5hyf8imi62y1x7gwzz1hajirni0801yxhds1qp4wqvf"))

(define rust-fnv-1.0.7
  (crate-source "fnv" "1.0.7"
                "1hc2mcqha06aibcaza94vbi81j6pr9a1bbxrxjfhc91zin8yr7iz"))

(define rust-foldhash-0.2.0
  (crate-source "foldhash" "0.2.0"
                "1nvgylb099s11xpfm1kn2wcsql080nqmnhj1l25bp3r2b35j9kkp"))

(define rust-font-types-0.12.7
  (crate-source "font-types" "0.12.7"
                "0pgks8skqzhjidjpxkyp154rl335pjf7yf6ydh17jjj6h7byjnl3"))

(define rust-form-urlencoded-1.2.2
  (crate-source "form_urlencoded" "1.2.2"
                "1kqzb2qn608rxl3dws04zahcklpplkd5r1vpabwga5l50d2v4k6b"))

(define rust-futures-channel-0.3.34
  (crate-source "futures-channel" "0.3.34"
                "1i4kwcanpaphn1ax62ci3nx176kglxqx0gnhzqpqdr1rkpbf7ydi"))

(define rust-futures-core-0.3.34
  (crate-source "futures-core" "0.3.34"
                "0pjgv4fx0np6hrs5sz5a2phabwv0z70yr51v03injbi44bjrkmlj"))

(define rust-futures-sink-0.3.34
  (crate-source "futures-sink" "0.3.34"
                "07cfvrgc3vxk6sw5g8a8dnrm1mzg6d5mwy08ywa1sgyhyxml4i0r"))

(define rust-futures-task-0.3.34
  (crate-source "futures-task" "0.3.34"
                "1zfilqs8nwlfqz4prk7ihvpp5avvzins87ibzlxzq5fhs7ipshfd"))

(define rust-futures-util-0.3.34
  (crate-source "futures-util" "0.3.34"
                "1g3r9ghzq7c2fh34lis43i72xavk9p84npgfwgb5vfpqcwjajl0d"))

(define rust-generic-array-0.14.7
  (crate-source "generic-array" "0.14.7"
                "16lyyrzrljfq424c3n8kfwkqihlimmsg5nhshbbp48np3yjrqr45"))

(define rust-getrandom-0.2.17
  (crate-source "getrandom" "0.2.17"
                "1l2ac6jfj9xhpjjgmcx6s1x89bbnw9x6j9258yy6xjkzpq0bqapz"))

(define rust-getrandom-0.3.4
  (crate-source "getrandom" "0.3.4"
                "1zbpvpicry9lrbjmkd4msgj3ihff1q92i334chk7pzf46xffz7c9"))

(define rust-getrandom-0.4.3
  (crate-source "getrandom" "0.4.3"
                "16b0202fkdwz3p2cyll82dv24ljbn0wiyy829v4lwbkbflyqh3ih"))

(define rust-gif-0.14.2
  (crate-source "gif" "0.14.2"
                "0n81js7vlb9bwrjb765sicza3k0vrihjddrgm2mvpbfr272gr37f"))

(define rust-glam-0.30.10
  (crate-source "glam" "0.30.10"
                "1a9as4c2sm3z9sczl2m6gn8fsfmg4iw8rrpinv8i58iphhz47z0r"))

(define rust-glifo-0.4.0
  (crate-source "glifo" "0.4.0"
                "0gzd4g2j6lgafah3yfylgd92z7d4phy8nfzccsqw2j2kvpg1h4lz"))

(define rust-glob-0.3.4
  (crate-source "glob" "0.3.4"
                "02zby4rsidb2ksrnysyrsaap7rk6wpp7vl5chflndafhl5gaisz4"))

(define rust-glow-0.18.0
  (crate-source "glow" "0.18.0"
                "11hk5m3sir58y17wj8dmjhak7apqyms4dc0g6z1ia1rbpaq1hci6"))

(define rust-gltf-1.4.1
  (crate-source "gltf" "1.4.1"
                "1xxcijdpjw6dlmbijb0n4qmhr94nb8n5902fqxmcw8sp34c1kkp3"))

(define rust-gltf-derive-1.4.1
  (crate-source "gltf-derive" "1.4.1"
                "0lac9yrbbyhdx9fvz8qijaxmskmqpisdnzl0difvmbrq2mqhw1ql"))

(define rust-gltf-json-1.4.1
  (crate-source "gltf-json" "1.4.1"
                "055b0fpwkhdw1glf2yha37lvvvaxc146bsg8fylb1sm7c2fny5z6"))

(define rust-guillotiere-0.7.0
  (crate-source "guillotiere" "0.7.0"
                "1ayh4kjj6wsl6qs6b9ca8i8iqx60938mhymj8z8vldlwk06ff5vb"))

(define rust-half-2.7.1
  (crate-source "half" "2.7.1"
                "0jyq42xfa6sghc397mx84av7fayd4xfxr4jahsqv90lmjr5xi8kf"))

(define rust-hash32-0.3.1
  (crate-source "hash32" "0.3.1"
                "01h68z8qi5gl9lnr17nz10lay8wjiidyjdyd60kqx8ibj090pmj7"))

(define rust-hashbrown-0.17.1
  (crate-source "hashbrown" "0.17.1"
                "0jmqz7i4yl6cm7rbn0i2ffkfrmwi6xkmzkaldr2v8bcsx2v0jngd"))

(define rust-hayro-0.8.0
  (crate-source "hayro" "0.8.0"
                "1bz2d54ikysb245fyay9bs5nvj7majhs7lnc6h61r93wrmdgyxa6"))

(define rust-hayro-ccitt-0.4.0
  (crate-source "hayro-ccitt" "0.4.0"
                "1b83znldy5cgw0j136gyxj4lnvmbiljmwgc51d49fr77fvcz0ri8"))

(define rust-hayro-cmap-0.1.0
  (crate-source "hayro-cmap" "0.1.0"
                "1xjbcvxacb026lhprnp407gzyfibvzxk59szvs2q873k63f8bli4"))

(define rust-hayro-interpret-0.8.0
  (crate-source "hayro-interpret" "0.8.0"
                "1gpzfb0hmkk9fggq2i74yjmzigyc83v0p6zc9j366fhnzxsg17dc"))

(define rust-hayro-jbig2-0.3.1
  (crate-source "hayro-jbig2" "0.3.1"
                "1a9md8n6lnxa67sbchzxpbr52hbhf3dl0mp8mvf2sngla1c043h0"))

(define rust-hayro-jpeg2000-0.4.1
  (crate-source "hayro-jpeg2000" "0.4.1"
                "0daqbm9d5xqyjd570jxrm2r3kxawd2zbh6w5kh5jd8ip9j1myb0j"))

(define rust-hayro-postscript-0.1.0
  (crate-source "hayro-postscript" "0.1.0"
                "1apwy4cbxccjj03hylm2ibrkg3g1d4ngqilmkfd16cs9cpq5wp48"))

(define rust-hayro-syntax-0.8.0
  (crate-source "hayro-syntax" "0.8.0"
                "09i0kn026g6dxpn4glz9g7xp6kyzk5sqyj0x111cnp96in6q3p3c"))

(define rust-heapless-0.9.3
  (crate-source "heapless" "0.9.3"
                "192s7fnk1mqacc16qr74bc86lqkfqwa5gp6q9s5va5cl7zc4pfi5"))

(define rust-heck-0.5.0
  (crate-source "heck" "0.5.0"
                "1sjmpsdl8czyh9ywl3qcsfsq9a307dg4ni2vnlwgnzzqhc4y0113"))

(define rust-hmac-0.13.0
  (crate-source "hmac" "0.13.0"
                "0gw6avmix6ah63lf70dapxhml4dlcakl9f2lnm6b0hdf6abvq0v3"))

(define rust-http-1.5.0
  (crate-source "http" "1.5.0"
                "1q4wpz5hb4cf37g3jrdyffrpa6ngidmd9wrfph92fddzprl3b3ci"))

(define rust-http-body-1.1.0
  (crate-source "http-body" "1.1.0"
                "0b5wj0rdj8p03k20q8x0jy249amg2db919fnmh7zcrgf2clqyana"))

(define rust-http-body-util-0.1.5
  (crate-source "http-body-util" "0.1.5"
                "07773iilap808wjp6vywlq15zkgwnswqzrv270zxvg2z9biry5i3"))

(define rust-httparse-1.10.1
  (crate-source "httparse" "1.10.1"
                "11ycd554bw2dkgw0q61xsa7a4jn1wb1xbfacmf3dbwsikvkkvgvd"))

(define rust-httpdate-1.0.3
  (crate-source "httpdate" "1.0.3"
                "1aa9rd2sac0zhjqh24c9xvir96g188zldkx0hr6dnnlx5904cfyz"))

(define rust-hybrid-array-0.4.15
  (crate-source "hybrid-array" "0.4.15"
                "05wsyp2n5gyf49qk51mblj9qyb15aay74m6fwmf74mpv1pqn9y17"))

(define rust-hyper-1.11.1
  (crate-source "hyper" "1.11.1"
                "0hxyikj5livhmw5q3x3ifyhphh1g2cjsc32nsg1jcyhflpx03d97"))

(define rust-hyper-util-0.1.20
  (crate-source "hyper-util" "0.1.20"
                "186zdc58hmm663csmjvrzgkr6jdh93sfmi3q2pxi57gcaqjpqm4n"))

(define rust-iana-time-zone-0.1.64
  (crate-source "iana-time-zone" "0.1.64"
                "1yz980fmhaq9bdkasz35z63az37ci6kzzfhya83kgdqba61pzr9k"))

(define rust-iana-time-zone-haiku-0.1.2
  (crate-source "iana-time-zone-haiku" "0.1.2"
                "17r6jmj31chn7xs9698r122mapq85mfnv98bb4pg6spm0si2f67k"))

(define rust-iced-x86-1.21.0
  (crate-source "iced-x86" "1.21.0"
                "0syz3rmxay68svl34r205g83lpzp6bzzq73l9xyllf3zikzpqi3w"))

(define rust-image-0.25.10
  (crate-source "image" "0.25.10"
                "0131b9fsd5grxf3lchfs2ci0rg8ga2mh1ygai7k2zh1k8cwq1aw5"))

(define rust-indexmap-2.14.2
  (crate-source "indexmap" "2.14.2"
                "0mf86hbjkkcd82cpq683bblbs0zwa8ndla96ci8p1ji6bl7ijknc"))

(define rust-inflections-1.1.1
  (crate-source "inflections" "1.1.1"
                "0yl3gas612q25c72lwf04405i87yxr02vgv3ckcnz2fyvhpmhmx2"))

(define rust-is-terminal-polyfill-1.70.2
  (crate-source "is_terminal_polyfill" "1.70.2"
                "15anlc47sbz0jfs9q8fhwf0h3vs2w4imc030shdnq54sny5i7jx6"))

(define rust-itertools-0.13.0
  (crate-source "itertools" "0.13.0"
                "11hiy3qzl643zcigknclh446qb9zlg4dpdzfkjaa9q9fqpgyfgj1"))

(define rust-itoa-1.0.18
  (crate-source "itoa" "1.0.18"
                "10jnd1vpfkb8kj38rlkn2a6k02afvj3qmw054dfpzagrpl6achlg"))

(define rust-java-locator-0.1.9
  (crate-source "java-locator" "0.1.9"
                "0kz6q5291c33bzavh9q9s0yqkhsn29gfhrg6fha9pib5whgnri09"))

(define rust-jni-0.21.1
  (crate-source "jni" "0.21.1"
                "15wczfkr2r45slsljby12ymf2hij8wi5b104ghck9byjnwmsm1qs"))

(define rust-jni-min-helper-0.3.4
  (crate-source "jni-min-helper" "0.3.4"
                "1xs5vb638hm6jv1fq59z1p9a4pbl7q7rvd396c7ip1d11fh70cwi"))

(define rust-jni-sys-0.3.1
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "jni-sys" "0.3.1"
                "0n1j8fbz081w1igfrpc79n6vgm7h3ik34nziy5fjgq5nz7hm59j1"))

(define rust-jni-sys-0.4.1
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "jni-sys" "0.4.1"
                "1wlahx6f2zhczdjqyn8mk7kshb8x5vsd927sn3lvw41rrf47ldy6"))

(define rust-jni-sys-macros-0.4.1
  (crate-source "jni-sys-macros" "0.4.1"
                "0r32gbabrak15a7p487765b5wc0jcna2yv88mk6m1zjqyi1bkh1q"))

(define rust-jpeg-decoder-0.3.2
  (crate-source "jpeg-decoder" "0.3.2"
                "01qs04rnackrc5xhw7w9difn2h3pqsdbhgdz7nqn9gklicfhz080"))

(define rust-js-sys-0.3.106
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "js-sys" "0.3.106"
                "1icwmpjw54lb7vg5926k5y4y5jbiih0zxhwgjwnzn475v90xk0vq"))

(define rust-kurbo-0.13.1
  (crate-source "kurbo" "0.13.1"
                "1qjhhjgwr9admlz6r1s7kp38dl8nbd95abhryrnr4av55z1xyq2b"))

(define rust-lazy-static-1.5.0
  (crate-source "lazy_static" "1.5.0"
                "1zk6dqqni0193xg6iijh7i3i44sryglwgvx20spdvwk3r6sbrlmv"))

(define rust-libbz2-rs-sys-0.2.5
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "libbz2-rs-sys" "0.2.5"
                "0k6vyakpz7h1m00mywbqkk3fq0lcjbmr8n5s6l3jds1k6wrmgcrl"))

(define rust-libc-0.2.191
  (crate-source "libc" "0.2.191"
                "02i4j7pjh129y92rijaia4576131fa2xjsii1dc3c1fnlv4qgkb5"))

(define rust-libloading-0.7.4
  (crate-source "libloading" "0.7.4"
                "17wbccnjvhjd9ibh019xcd8kjvqws8lqgq86lqkpbgig7gyq0wxn"))

(define rust-libloading-0.8.9
  (crate-source "libloading" "0.8.9"
                "0mfwxwjwi2cf0plxcd685yxzavlslz7xirss3b9cbrzyk4hv1i6p"))

(define rust-libloading-0.9.0
  (crate-source "libloading" "0.9.0"
                "0q4bvhp4kqy2v3bw4cn2bmyq73hskqd1ansa9125gfq5x0ns4k3m"))

(define rust-libredox-0.1.25
  (crate-source "libredox" "0.1.25"
                "078pc91l1c1w9hbzi7m4ph5qjnk4i2zgsqhg4hx80yh7yv591zv1"))

(define rust-linebender-resource-handle-0.1.1
  (crate-source "linebender_resource_handle" "0.1.1"
                "1x34mrmqan0m3m9xf2iy6vpkcx6vwiiyzm2g3ixqdi56rimzz9fl"))

(define rust-lock-api-0.4.14
  (crate-source "lock_api" "0.4.14"
                "0rg9mhx7vdpajfxvdjmgmlyrn20ligzqvn8ifmaz7dc79gkrjhr2"))

(define rust-log-0.4.29
  (crate-source "log" "0.4.29"
                "15q8j9c8g5zpkcw0hnd6cf2z7fxqnvsjh3rw5mv5q10r83i34l2y"))

(define rust-lzma-rust2-0.22.0
  (crate-source "lzma-rust2" "0.22.0"
                "1fx3qa3jxv358fhgdihj8maqqy8s8yv7im9n68j2bp1949scjxvj"))

(define rust-lzma-rust2-0.23.0
  (crate-source "lzma-rust2" "0.23.0"
                "1apwn665q6xhx31k53f60w7308fbf70fy1qsn3yqm21frlznzi7i"))

(define rust-managed-0.8.0
  (crate-source "managed" "0.8.0"
                "13b1j5gpm55jxk24qrbpc25j0ds47bkk9g83d04kp50ab9r8va0c"))

(define rust-matchit-0.8.4
  (crate-source "matchit" "0.8.4"
                "1hzl48fwq1cn5dvshfly6vzkzqhfihya65zpj7nz7lfx82mgzqa7"))

(define rust-md-5-0.11.0
  (crate-source "md-5" "0.11.0"
                "166yqj8b11pawpys7knnn77cr618cby2iywpp0dq4dh3b4gl9dk9"))

(define rust-memchr-2.8.3
  (crate-source "memchr" "2.8.3"
                "161xa63ipfanf8v3nb82xd5hqgydv55nzw59wyngqbz6alfaz2yg"))

(define rust-memmap2-0.9.11
  (crate-source "memmap2" "0.9.11"
                "1h4qnzgarnn488ljjpg9ns5y4bw0sq0xv0fj0iqywagjnz8rw8fi"))

(define rust-midir-0.11.1
  (crate-source "midir" "0.11.1"
                "0chqh96cwv812gb5qgsna8qqfx7dgbvipyv1zwrb0rx6a298p9gy"))

(define rust-mime-0.3.17
  (crate-source "mime" "0.3.17"
                "16hkibgvb9klh0w0jk5crr5xv90l3wlf77ggymzjmvl1818vnxv8"))

(define rust-miniz-oxide-0.8.9
  (crate-source "miniz_oxide" "0.8.9"
                "05k3pdg8bjjzayq3rf0qhpirq9k37pxnasfn4arbs17phqn6m9qz"))

(define rust-miniz-oxide-0.9.1
  (crate-source "miniz_oxide" "0.9.1"
                "0k2bgjzk2sbsynpsv4wizwxbqp6vs7g08y5anbkrh3l6a15bqgxn"))

(define rust-mio-1.2.3
  (crate-source "mio" "1.2.3"
                "1n5ryp7j5fga38z7php5yy9k7ia24rp6cl9gm27zwar6khz4862b"))

(define rust-moxcms-0.8.1
  (crate-source "moxcms" "0.8.1"
                "0jz4fd5f7pdn1rngqc96lxriqjkym1lswdhdbjr037s8p9ac31dv"))

(define rust-ndk-context-0.1.1
  (crate-source "ndk-context" "0.1.1"
                "12sai3dqsblsvfd1l1zab0z6xsnlha3xsfl7kagdnmj3an3jvc17"))

(define rust-nix-0.31.3
  (crate-source "nix" "0.31.3"
                "0gbwnjfny9rq9hl5bz4ry520n9rnfknna4bg88n66f7zx3yx486g"))

(define rust-num-complex-0.4.6
  (crate-source "num-complex" "0.4.6"
                "15cla16mnw12xzf5g041nxbjjm9m85hdgadd5dl5d0b30w9qmy3k"))

(define rust-num-derive-0.4.2
  (crate-source "num-derive" "0.4.2"
                "00p2am9ma8jgd2v6xpsz621wc7wbn1yqi71g15gc3h67m7qmafgd"))

(define rust-num-traits-0.2.19
  (crate-source "num-traits" "0.2.19"
                "0h984rhdkkqd4ny9cif7y2azl3xdfb7768hb9irhpsch4q3gq787"))

(define rust-objc2-0.6.4
  (crate-source "objc2" "0.6.4"
                "17x8qpl512frscfqbmgjr20kg3y4r0xdqxphja17dz5f0znsh4is"))

(define rust-objc2-encode-4.1.0
  (crate-source "objc2-encode" "4.1.0"
                "0cqckp4cpf68mxyc2zgnazj8klv0z395nsgbafa61cjgsyyan9gg"))

(define rust-once-cell-1.21.4
  (crate-source "once_cell" "1.21.4"
                "0l1v676wf71kjg2khch4dphwh1jp3291ffiymr2mvy1kxd5kwz4z"))

(define rust-once-cell-polyfill-1.70.2
  (crate-source "once_cell_polyfill" "1.70.2"
                "1zmla628f0sk3fhjdjqzgxhalr2xrfna958s632z65bjsfv8ljrq"))

(define rust-oorandom-11.1.5
  (crate-source "oorandom" "11.1.5"
                "07mlf13z453fq01qff38big1lh83j8l6aaglf63ksqzzqxc0yyfn"))

(define rust-openxr-0.22.0
  (crate-source "openxr" "0.22.0"
                "1rlxnwbl22zcnmlgnmydyp6zgfrkivnz4y3vaz5mn61zgn7hqxsk"))

(define rust-openxr-sys-0.14.0
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "openxr-sys" "0.14.0"
                "0xw8lk3m8is30pzgwbrq857wc3v2v4782yjvknv69fg7rr85vfzy"))

(define rust-option-ext-0.2.0
  (crate-source "option-ext" "0.2.0"
                "0zbf7cx8ib99frnlanpyikm1bx8qn8x602sw1n7bg6p9x94lyx04"))

(define rust-oxideav-cinepak-0.0.3
  (crate-source "oxideav-cinepak" "0.0.3"
                "0dc8c5b6k2bm722h11lwy586visxgwlighckr073myid8jihwalr"))

(define rust-oxideav-core-0.1.42
  (crate-source "oxideav-core" "0.1.42"
                "0kf1p4wl3gmxngpll5qcsmrj9csn9i5sgmsiqkq10kjmrpr3w00n"))

(define rust-oxideav-indeo-0.0.5
  (crate-source "oxideav-indeo" "0.0.5"
                "0xpzqgfamrnh8smihjh0a2hzyr4ca1hx3xcjy81m7136n464kb05"))

(define rust-oxideav-mp2-0.0.10
  (crate-source "oxideav-mp2" "0.0.10"
                "1qaflwpx1mkbr6nww7cxnklq5iph4liyjmhz7p74sbgm39j35h8r"))

(define rust-oxideav-mpeg12video-0.0.13
  (crate-source "oxideav-mpeg12video" "0.0.13"
                "0xk7h6s4ljgd9w93kqmr4rj9lvyyz7jm8r2jxi6wc9v8g3x0941z"))

(define rust-page-size-0.6.0
  (crate-source "page_size" "0.6.0"
                "1nj0rrwpvagagssljbm29ww1iyrrg15p1q4sk70r2cfi9qcv5m9h"))

(define rust-parking-lot-0.12.5
  (crate-source "parking_lot" "0.12.5"
                "06jsqh9aqmc94j2rlm8gpccilqm6bskbd67zf6ypfc0f4m9p91ck"))

(define rust-parking-lot-core-0.9.12
  (crate-source "parking_lot_core" "0.9.12"
                "1hb4rggy70fwa1w9nb0svbyflzdc69h047482v2z3sx2hmcnh896"))

(define rust-peniko-0.6.1
  (crate-source "peniko" "0.6.1"
                "19nchgi51gv10di1ppsivzscbp3irnkc0v8hvf5rjbhd6scq5743"))

(define rust-percent-encoding-2.3.2
  (crate-source "percent-encoding" "2.3.2"
                "083jv1ai930azvawz2khv7w73xh8mnylk7i578cifndjn5y64kwv"))

(define rust-phf-0.13.1
  (crate-source "phf" "0.13.1"
                "1pzswx5gdglgjgp4azyzwyr4gh031r0kcnpqq6jblga72z3jsmn1"))

(define rust-phf-generator-0.13.1
  (crate-source "phf_generator" "0.13.1"
                "0dwpp11l41dy9mag4phkyyvhpf66lwbp79q3ik44wmhyfqxcwnhk"))

(define rust-phf-macros-0.13.1
  (crate-source "phf_macros" "0.13.1"
                "1vv9h8pr7xh18sigpvq1hxc8q9nmjmv6gdpqsp65krxiahmh6bw1"))

(define rust-phf-shared-0.13.1
  (crate-source "phf_shared" "0.13.1"
                "0rpjchnswm0x5l4mz9xqfpw0j4w68sjvyqrdrv13h7lqqmmyyzz5"))

(define rust-pic-scale-0.7.12
  (crate-source "pic-scale" "0.7.12"
                "123jy1w7ryls5gffbc9cjmn0sjlqalfhipjjqapcqnnk8pv0znvf"))

(define rust-pin-project-lite-0.2.17
  (crate-source "pin-project-lite" "0.2.17"
                "1kfmwvs271si96zay4mm8887v5khw0c27jc9srw1a75ykvgj54x8"))

(define rust-pkg-config-0.3.34
  (crate-source "pkg-config" "0.3.34"
                "0j05h08nzg0q8rf6lzw7nry0b7kn7x97vc9n4hwrl52fqzxn9d7n"))

(define rust-png-0.18.1
  (crate-source "png" "0.18.1"
                "0qca282xp8a6d7mikxrwji3f52mjn4vnqxz2v9iz5adj665rnxk0"))

(define rust-polycool-0.4.0
  (crate-source "polycool" "0.4.0"
                "19m52bzlr779l2ci8vpqp9qxyrlfaq4h5m5cbkvxanpb17f6snah"))

(define rust-ppmd-rust-1.5.0
  (crate-source "ppmd-rust" "1.5.0"
                "1wfg4rbwy0s0jkhjilakvz6f9ay22rsq4w60gjx2lrd7p607qshr"))

(define rust-ppv-lite86-0.2.21
  (crate-source "ppv-lite86" "0.2.21"
                "1abxx6qz5qnd43br1dd9b2savpihzjza8gb4fbzdql1gxp2f7sl5"))

(define rust-proc-macro-error-attr3-3.1.1
  (crate-source "proc-macro-error-attr3" "3.1.1"
                "1nlrfz115hhkay75nrk1faj5y6w84pdfbzcz2spf2q1k2ca4smly"))

(define rust-proc-macro-error3-3.1.1
  (crate-source "proc-macro-error3" "3.1.1"
                "0cr2am1lpa4asmayrdz9ia8mh5akv8fkp491dc824v23ndql83cg"))

(define rust-proc-macro2-1.0.107
  (crate-source "proc-macro2" "1.0.107"
                "1nb6ly8kp65f724kj73ippc7lvydss24sm2vagk6qpklpg4pwplq"))

(define rust-process-path-0.1.4
  (crate-source "process_path" "0.1.4"
                "0wb19xf4dpvkpz2svj5qjwi9ws06p2k8y8gfp87ymqmkn0gg2xpn"))

(define rust-pxfm-0.1.30
  (crate-source "pxfm" "0.1.30"
                "1slrnbxd0nc96sny6x50ss1sm9ci0gig0fp1w8mw0pkgm5prapfm"))

(define rust-quote-1.0.47
  (crate-source "quote" "1.0.47"
                "00ch0yyzvv6s671ik0kcsbw8nigdaj2g3fr61kcahwx48aqlvgqz"))

(define rust-r-efi-5.3.0
  (crate-source "r-efi" "5.3.0"
                "03sbfm3g7myvzyylff6qaxk4z6fy76yv860yy66jiswc2m6b7kb9"))

(define rust-r-efi-6.0.0
  (crate-source "r-efi" "6.0.0"
                "1gyrl2k5fyzj9k7kchg2n296z5881lg7070msabid09asp3wkp7q"))

(define rust-rand-0.9.5
  (crate-source "rand" "0.9.5"
                "0hbvllk8g28mqjld6hqmckk69w296qpzg95whm3didsyg46ivvxr"))

(define rust-rand-chacha-0.9.0
  (crate-source "rand_chacha" "0.9.0"
                "1jr5ygix7r60pz0s1cv3ms1f6pd1i9pcdmnxzzhjc3zn3mgjn0nk"))

(define rust-rand-core-0.9.5
  (crate-source "rand_core" "0.9.5"
                "0g6qc5r3f0hdmz9b11nripyp9qqrzb0xqk9piip8w8qlvqkcibvn"))

(define rust-read-fonts-0.41.0
  (crate-source "read-fonts" "0.41.0"
                "02c7q458gz6cfsyryiss5w6xp0k8dl2n4l1gncjrhidg9mkpssh4"))

(define rust-read-fonts-0.43.3
  (crate-source "read-fonts" "0.43.3"
                "1siqv9lamhgdc1h7wk0c09v192nqpy2jhh5zn1wc8mhp4p7qlp00"))

(define rust-redox-syscall-0.5.18
  (crate-source "redox_syscall" "0.5.18"
                "0b9n38zsxylql36vybw18if68yc9jczxmbyzdwyhb9sifmag4azd"))

(define rust-redox-users-0.5.3
  (crate-source "redox_users" "0.5.3"
                "1h4g0g0zlyvqf40kf420812bcw5g9gqvjrqc9cly2yhszz06bp30"))

(define rust-regex-1.13.1
  (crate-source "regex" "1.13.1"
                "1391a0a4100ik8cp7l577p3ip3haqq03rd9c5vdr7vcfdixj687h"))

(define rust-regex-automata-0.4.18
  (crate-source "regex-automata" "0.4.18"
                "1cml0rm0ssqfkibh9nh3gy4b6hbsbicj1rihpwf2a4v4nawm71dd"))

(define rust-regex-lite-0.1.9
  (crate-source "regex-lite" "0.1.9"
                "0wzr31ysmiy9sw48i36raqbm1iyk2xnq0lp4zbs6fzi47p3k9f6a"))

(define rust-regex-syntax-0.8.11
  (crate-source "regex-syntax" "0.8.11"
                "1m25h5q2wp976fb9gc3dsc9l99svcvd5cri8lncb51c46ydgzxnn"))

(define rust-ring-0.17.14
  (crate-source "ring" "0.17.14"
                "1dw32gv19ccq4hsx3ribhpdzri1vnrlcfqb2vj41xn4l49n9ws54"))

(define rust-rustc-hash-2.1.3
  (crate-source "rustc-hash" "2.1.3"
                "0bbla578m87qmf3yr55q49l97gxn7z0ha1dwqlnvwwc58ad7y7kb"))

(define rust-rustc-version-0.4.1
  (crate-source "rustc_version" "0.4.1"
                "14lvdsmr5si5qbqzrajgb6vfn69k0sfygrvfvr2mps26xwi3mjyg"))

(define rust-rustls-0.23.46
  (crate-source "rustls" "0.23.46"
                "1pwg7i8drr70374amj96952cils9mpwyijd5rx1mqdp9q3c3pqa8"))

(define rust-rustls-pki-types-1.15.1
  (crate-source "rustls-pki-types" "1.15.1"
                "15hakk4pcvr5278cazgw9qf2r7gdg09rg5pivbyd3dbyih12aj9g"))

(define rust-rustls-webpki-0.103.15
  (crate-source "rustls-webpki" "0.103.15"
                "1hhanq3lz384v4nccacnjfwsyy99n3yc6m6iw8kljz8yicfwzhzk"))

(define rust-rustversion-1.0.22
  (crate-source "rustversion" "1.0.22"
                "0vfl70jhv72scd9rfqgr2n11m5i9l1acnk684m2w83w0zbqdx75k"))

(define rust-rustysynth-1.3.8
  (crate-source "rustysynth" "1.3.8"
                "0m49hsjgz57dbab6jsy1sc63p5489a9iik7fqfjggdxihzmcyjzs"))

(define rust-ryu-1.0.23
  (crate-source "ryu" "1.0.23"
                "0zs70sg00l2fb9jwrf6cbkdyscjs53anrvai2hf7npyyfi5blx4p"))

(define rust-same-file-1.0.6
  (crate-source "same-file" "1.0.6"
                "00h5j1w87dmhnvbv9l8bic3y7xxsnjmssvifw2ayvgx9mb1ivz4k"))

(define rust-scopeguard-1.2.0
  (crate-source "scopeguard" "1.2.0"
                "0jcz9sd47zlsgcnm1hdw0664krxwb5gczlif4qngj2aif8vky54l"))

(define rust-sdl3-0.22.0
  (crate-source "sdl3" "0.22.0"
                "1m44c382zm7k8126f0pigd79jv13dl5kan6p2dzng1n747ndnwim"))

(define rust-sdl3-sys-0.7.3+SDL-3.4.20
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "sdl3-sys" "0.7.3+SDL-3.4.20"
                "04bxn7fd92lqnmp1hawwchfia9xvjdxw47m73qdahafg5d6xls0f"))

(define rust-semver-1.0.28
  (crate-source "semver" "1.0.28"
                "1kaimrpy876bcgi8bfj0qqfxk77zm9iz2zhn1hp9hj685z854y4a"))

(define rust-serde-1.0.229
  (crate-source "serde" "1.0.229"
                "1fp04fq4a79bpm61xz1zy0pbz4kpc7d771zii1k3inmszq55jj21"))

(define rust-serde-core-1.0.229
  (crate-source "serde_core" "1.0.229"
                "0j1ajiha76h3nmd976il9li6975k121xa7jb39ws8n0yqp4s5p37"))

(define rust-serde-derive-1.0.229
  (crate-source "serde_derive" "1.0.229"
                "0j4k63i7h1bikxwz2c89ig0hrwbnl9mz1czn85xx99x5cc9dg9g7"))

(define rust-serde-json-1.0.151
  (crate-source "serde_json" "1.0.151"
                "051zww7lvpw147vvwss1ng6w587qyrkzg75fvj08q2dfrmgbahf8"))

(define rust-serde-path-to-error-0.1.20
  (crate-source "serde_path_to_error" "0.1.20"
                "0mxls44p2ycmnxh03zpnlxxygq42w61ws7ir7r0ba6rp5s1gza8h"))

(define rust-serde-spanned-1.1.2
  (crate-source "serde_spanned" "1.1.2"
                "0b0crd16vvp0n81pgh0ldi3apld0ph5ywsrml80y5v2ynnz26xaf"))

(define rust-serde-urlencoded-0.7.1
  (crate-source "serde_urlencoded" "0.7.1"
                "1zgklbdaysj3230xivihs30qi5vkhigg323a9m62k8jwf4a1qjfk"))

(define rust-sevenz-rust2-0.24.1
  (crate-source "sevenz-rust2" "0.24.1"
                "00g3h2l4k5y9fnigbmy1mxjc9iq2vvl37x4ywh4zv6r8x306h31g"))

(define rust-sha1-0.10.7
  (crate-source "sha1" "0.10.7"
                "1f632d529qzz95yrprr632w1fxqkrv6b6jksjc11vnzl049lay59"))

(define rust-sha2-0.11.1
  (crate-source "sha2" "0.11.1"
                "06ddr559jvwx17d7847l6i1g4hrlwy39j0yimjwwfskxxfdhdms7"))

(define rust-shlex-1.3.0
  (crate-source "shlex" "1.3.0"
                "0r1y6bv26c1scpxvhg2cabimrmwgbp4p3wy6syj9n0c4s3q2znhg"))

(define rust-simd-adler32-0.3.10
  (crate-source "simd-adler32" "0.3.10"
                "1sny4y2qa5mwyxx5x59ln2p02vsdh92004njlslnx98imjc9489s"))

(define rust-siphasher-1.0.4
  (crate-source "siphasher" "1.0.4"
                "0mn28y43123jdpskdn6r9wibmn066f7h30zkkqn88bd6hj8zxx1k"))

(define rust-skrifa-0.44.0
  (crate-source "skrifa" "0.44.0"
                "0s5a3fnyrxfv514vjjrn268lyhihmh5nb9fyv7cp4ghx5gbbg6l1"))

(define rust-skrifa-0.46.2
  (crate-source "skrifa" "0.46.2"
                "1ml730frd5r855hka0a134wx2sbpa4ss2dssajf8iyq7lnyvxznl"))

(define rust-slab-0.4.12
  (crate-source "slab" "0.4.12"
                "1xcwik6s6zbd3lf51kkrcicdq2j4c1fw0yjdai2apy9467i0sy8c"))

(define rust-slotmap-1.1.1
  (crate-source "slotmap" "1.1.1"
                "0f20xf53zaysx9ydzkwwqm6hsjyb8lj2j6amhg57iln3jcy8rmdx"))

(define rust-smallvec-1.16.1
  (crate-source "smallvec" "1.16.1"
                "14gqvsqdli51r1bii3hfqv5vx1b9r0gic4br0x9fsixmy5b70ims"))

(define rust-smoltcp-0.14.0
  (crate-source "smoltcp" "0.14.0"
                "03wq05ghg77q2b6pbld4w4qpx96iylm4kp9p9993avkcsn5b5y5n"))

(define rust-socket2-0.6.5
  (crate-source "socket2" "0.6.5"
                "1m7diygswpvlpvrxd6ap169nxgax014jr8220nqlr3bzyb3y5lf3"))

(define rust-stable-deref-trait-1.2.1
  (crate-source "stable_deref_trait" "1.2.1"
                "15h5h73ppqyhdhx6ywxfj88azmrpml9gl6zp3pwy2malqa6vxqkc"))

(define rust-strsim-0.11.1
  (crate-source "strsim" "0.11.1"
                "0kzvqlw8hxqb7y598w1s0hxlnmi84sg5vsipp3yg5na5d1rvba3x"))

(define rust-subtle-2.6.1
  (crate-source "subtle" "2.6.1"
                "14ijxaymghbl1p0wql9cib5zlwiina7kall6w7g89csprkgbvhhk"))

(define rust-symphonia-0.6.1
  (crate-source "symphonia" "0.6.1"
                "0914y0kjfzdrp2xlasqayfaysmd1gjxrxvmmrbhd95mnjrmfzvd7"))

(define rust-symphonia-bundle-flac-0.6.1
  (crate-source "symphonia-bundle-flac" "0.6.1"
                "14kqi9lma3haj1cr7vr2fc7ih7njcvz1w454135ggy7n9z1xa1b4"))

(define rust-symphonia-bundle-mp3-0.6.1
  (crate-source "symphonia-bundle-mp3" "0.6.1"
                "1paa9fvhl17j1crqqax707lqsxbv1i11pc5kvxvzdgqnhzy5zslq"))

(define rust-symphonia-codec-pcm-0.6.1
  (crate-source "symphonia-codec-pcm" "0.6.1"
                "1skf9dn9q3l4qrfa4p3qnz0301az35qladyx5xa47gmchrbafjz0"))

(define rust-symphonia-codec-vorbis-0.6.1
  (crate-source "symphonia-codec-vorbis" "0.6.1"
                "11p9qhd37fnb3y4gvnyriagn5yagh2184lrwd363fqbrrx7hpnbk"))

(define rust-symphonia-common-0.6.1
  (crate-source "symphonia-common" "0.6.1"
                "1i6p2amsvia21c99np8ysiqpplph9jf2akk193fqr6zc3363zk1a"))

(define rust-symphonia-core-0.6.1
  (crate-source "symphonia-core" "0.6.1"
                "1q7n6yj9c46ca99fz0cn63jhbv4kw3bq9mn3s184g7ar9n315i01"))

(define rust-symphonia-format-ogg-0.6.1
  (crate-source "symphonia-format-ogg" "0.6.1"
                "157r6fl97z2pnpg5n464n2djivvy6xp6sayq519h7iz3yzkram0b"))

(define rust-symphonia-format-riff-0.6.1
  (crate-source "symphonia-format-riff" "0.6.1"
                "1gnsnz4xyfbj5w6536vk0jni8y8w0yv09jfpdigim31s10lhkxqz"))

(define rust-symphonia-metadata-0.6.1
  (crate-source "symphonia-metadata" "0.6.1"
                "1il75jg671df0sl613g4sx64x9g5ss7pdh6vgkpvsxsxf2bklwc3"))

(define rust-syn-2.0.119
  (crate-source "syn" "2.0.119"
                "15vjy620l91a3q4n4f4gzhnflmdr6pnm38v2m6cpk86i8av32a47"))

(define rust-syn-3.0.6
  (crate-source "syn" "3.0.6"
                "1vmw7s58rzrs926nv5m06x7qbgswm1aa9iw3s1bj5var47kyi4w5"))

(define rust-sync-wrapper-1.0.2
  (crate-source "sync_wrapper" "1.0.2"
                "0qvjyasd6w18mjg5xlaq5jgy84jsjfsvmnn12c13gypxbv75dwhb"))

(define rust-synstructure-0.14.0
  (crate-source "synstructure" "0.14.0"
                "00kzyz38xqvs7x1dn6rp64y0ckly4m7ywf3qk3qkgqfzs3nh85wh"))

(define rust-text-io-0.1.13
  (crate-source "text_io" "0.1.13"
                "058ifqlmnf15jy7rr1mm20m2sw8hx6aqj7c40d70k4k2n2ikr3ad"))

(define rust-thiserror-1.0.69
  (crate-source "thiserror" "1.0.69"
                "0lizjay08agcr5hs9yfzzj6axs53a2rgx070a1dsi3jpkcrzbamn"))

(define rust-thiserror-2.0.20
  (crate-source "thiserror" "2.0.20"
                "0kxs6p295jffxhzaxpxv1dwaaf5iqlm6sx8h0djp6ancbxgj71pc"))

(define rust-thiserror-impl-1.0.69
  (crate-source "thiserror-impl" "1.0.69"
                "1h84fmn2nai41cxbhk6pqf46bxqq1b344v8yz089w1chzi76rvjg"))

(define rust-thiserror-impl-2.0.20
  (crate-source "thiserror-impl" "2.0.20"
                "1bwjc94gi0xn5jz26h1a8bjj1wdkvvr6jifamyc4mp9n28zcs15w"))

(define rust-tinytemplate-1.2.1
  (crate-source "tinytemplate" "1.2.1"
                "1g5n77cqkdh9hy75zdb01adxn45mkh9y40wdr7l68xpz35gnnkdy"))

(define rust-tokio-1.54.1
  (crate-source "tokio" "1.54.1"
                "18wn0c3yvy6ld8yis0fw6rqkc4rwnmv5mav4fan6zljqa8jx6bxm"))

(define rust-tokio-macros-2.7.2
  (crate-source "tokio-macros" "2.7.2"
                "03kvy2r5gr4zccm4vdx8vvv3q69kbjc1b006rs11aibz74m3lxvq"))

(define rust-tokio-tungstenite-0.29.0
  (crate-source "tokio-tungstenite" "0.29.0"
                "0p4i0a9fwhn92y4ybc0z75pc8hn2hjjgnlymminqb1c5h9ga0wlg"))

(define rust-toml-1.1.8+spec-1.1.0
  (crate-source "toml" "1.1.8+spec-1.1.0"
                "13b7kqvw7aa4x08i03d2fpima1i75v0lqxl0wrmisx6qwh09wj10"))

(define rust-toml-datetime-1.1.2+spec-1.1.0
  (crate-source "toml_datetime" "1.1.2+spec-1.1.0"
                "0lrhcmqvhjr259w4f2kijya7fgi0kpmhg9fb3m144v3cj1kxg1ib"))

(define rust-toml-parser-1.1.5+spec-1.1.0
  (crate-source "toml_parser" "1.1.5+spec-1.1.0"
                "0k3lljyi4zxchdklaqghkwbl7wkd2ab1w16hlyniqzid0fl979ms"))

(define rust-toml-writer-1.1.3+spec-1.1.0
  (crate-source "toml_writer" "1.1.3+spec-1.1.0"
                "0w17cps8mfg7wcwyp0gggi9cpgmxldb9pwl55qp8ssq5zj6bvg86"))

(define rust-tower-0.5.3
  (crate-source "tower" "0.5.3"
                "1m5i3a2z1sgs8nnz1hgfq2nr4clpdmizlp1d9qsg358ma5iyzrgb"))

(define rust-tower-layer-0.3.3
  (crate-source "tower-layer" "0.3.3"
                "03kq92fdzxin51w8iqix06dcfgydyvx7yr6izjq0p626v9n2l70j"))

(define rust-tower-service-0.3.3
  (crate-source "tower-service" "0.3.3"
                "1hzfkvkci33ra94xjx64vv3pp0sq346w06fpkcdwjcid7zhvdycd"))

(define rust-tracing-0.1.44
  (crate-source "tracing" "0.1.44"
                "006ilqkg1lmfdh3xhg3z762izfwmxcvz0w7m4qx2qajbz9i1drv3"))

(define rust-tracing-core-0.1.36
  (crate-source "tracing-core" "0.1.36"
                "16mpbz6p8vd6j7sf925k9k8wzvm9vdfsjbynbmaxxyq6v7wwm5yv"))

(define rust-tungstenite-0.29.0
  (crate-source "tungstenite" "0.29.0"
                "1f7673dhqbfxc0f2ccyiyqhv882nkialnzm5qb3vkbwky8m1a0bc"))

(define rust-typed-path-0.13.0
  (crate-source "typed-path" "0.13.0"
                "07jy8i3k23d02g9g30xyr5f0mbxijjb38brdcqlg1l4c7n19is4w"))

(define rust-typenum-1.20.1
  (crate-source "typenum" "1.20.1"
                "086s9ly0906kw5yw41249fba97w5zfxf03pyfwdkffvcprqfixdn"))

(define rust-unicode-ident-1.0.22
  (crate-source "unicode-ident" "1.0.22"
                "1x8xrz17vqi6qmkkcqr8cyf0an76ig7390j9cnqnk47zyv2gf4lk"))

(define rust-untrusted-0.9.0
  (crate-source "untrusted" "0.9.0"
                "1ha7ib98vkc538x0z60gfn0fc5whqdd85mb87dvisdcaifi6vjwf"))

(define rust-ureq-3.5.0
  (crate-source "ureq" "3.5.0"
                "0swn9kwfmakbd7r4cshq7jz2za3r1cmpg2ir3a2nm8sqazq3zsfd"))

(define rust-ureq-proto-0.6.5
  (crate-source "ureq-proto" "0.6.5"
                "08p98vprc5bxqy3vm0as5qxa19a3gwasws4m85cpv7886vy865c4"))

(define rust-utf8-zero-0.8.1
  (crate-source "utf8-zero" "0.8.1"
                "0vjsmwd1k2wwlsn1phi7mrcjxn4bv8fzk24caxyaw2slr51s1h5q"))

(define rust-utf8parse-0.2.2
  (crate-source "utf8parse" "0.2.2"
                "088807qwjq46azicqwbhlmzwrbkz7l4hpw43sdkdyyk524vdxaq6"))

(define rust-uuid-1.29.3
  (crate-source "uuid" "1.29.3"
                "0r1v5bh3xrdqgrywfmg9yqplyjm018a5gs0345qvvx52zxfv251w"))

(define rust-vcpkg-0.2.15
  (crate-source "vcpkg" "0.2.15"
                "09i4nf5y8lig6xgj3f7fyrvzd3nlaw4znrihw8psidvv5yk4xkdc"))

(define rust-vello-common-0.3.0
  (crate-source "vello_common" "0.3.0"
                "1w97c3il8yzgsxbfwyxk2qd63a3h6ylpabzlixfd5g286pjzphkk"))

(define rust-vello-cpu-0.3.0
  (crate-source "vello_cpu" "0.3.0"
                "04jjacvzww48b6fl2h2zv687bdvy8hkbb2y7rgvar9mv9x1fq7zd"))

(define rust-version-check-0.9.5
  (crate-source "version_check" "0.9.5"
                "0nhhi4i5x89gm911azqbn7avs9mdacw2i3vcz3cnmz3mv4rqz4hb"))

(define rust-vswhom-0.1.0
  (crate-source "vswhom" "0.1.0"
                "12v0fjjzxdc3y5c0lcwycfhphz7zf2s06hl5krwhawah0xzrp5xy"))

(define rust-vswhom-sys-0.1.3
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "vswhom-sys" "0.1.3"
                "0l0i4fijapsybmfckfqh53yqxsg0bm5ikja6vz8ngw0zpm67w1pv"))

(define rust-walkdir-2.5.0
  (crate-source "walkdir" "2.5.0"
                "0jsy7a710qv8gld5957ybrnc07gavppp963gs32xk4ag8130jy99"))

(define rust-wasi-0.11.1+wasi-snapshot-preview1
  (crate-source "wasi" "0.11.1+wasi-snapshot-preview1"
                "0jx49r7nbkbhyfrfyhz0bm4817yrnxgd3jiwwwfv0zl439jyrwyc"))

(define rust-wasip2-1.0.4+wasi-0.2.12
  (crate-source "wasip2" "1.0.4+wasi-0.2.12"
                "11wl7lqwq4pbmlmzr6n7bwz0hzy1z6sxc4554bkmrr86w4vznzmn"))

(define rust-wasm-bindgen-0.2.129
  (crate-source "wasm-bindgen" "0.2.129"
                "02flhqld01jqb6vbfyx1gb8s78g1pnq2164daxad93y6mhrlzdcv"))

(define rust-wasm-bindgen-macro-0.2.129
  (crate-source "wasm-bindgen-macro" "0.2.129"
                "0dc5xq09sy1v9ns1fhb0cnyqz5p1wcjjvkdmxskj9qhnbg1x0a9f"))

(define rust-wasm-bindgen-macro-support-0.2.129
  (crate-source "wasm-bindgen-macro-support" "0.2.129"
                "1dx6w90f14avmhri7ss9lyz03060g6475r4axy3bm7biqf5ill3g"))

(define rust-wasm-bindgen-shared-0.2.129
  (crate-source "wasm-bindgen-shared" "0.2.129"
                "1ilmp5d3sl8lrq9djhcs90gk66yvk8mgwk4sfrvpvkd75b2wkw13"))

(define rust-web-sys-0.3.106
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "web-sys" "0.3.106"
                "195bd1m14w3hsw5fg3sr938mh7y4cb260d0sq6a6brffxjfin9l8"))

(define rust-web-time-1.1.0
  (crate-source "web-time" "1.1.0"
                "1fx05yqx83dhx628wb70fyy10yjfq1jpl20qfqhdkymi13rq0ras"))

(define rust-webpki-roots-1.0.11
  (crate-source "webpki-roots" "1.0.11"
                "0wgidma8qmksdhmx8pnbpg8m1zx08llqbqz7gn7br1xjnaxq1wpm"))

(define rust-weezl-0.1.12
  (crate-source "weezl" "0.1.12"
                "122a1dhha6cib5az4ihcqlh60ns2bi6rskdv875p94lbvj6wk2m2"))

(define rust-winapi-0.3.9
  (crate-source "winapi" "0.3.9"
                "06gl025x418lchw1wxj64ycr7gha83m44cjr5sarhynd9xkrm0sw"))

(define rust-winapi-i686-pc-windows-gnu-0.4.0
  (crate-source "winapi-i686-pc-windows-gnu" "0.4.0"
                "1dmpa6mvcvzz16zg6d5vrfy4bxgg541wxrcip7cnshi06v38ffxc"))

(define rust-winapi-util-0.1.11
  (crate-source "winapi-util" "0.1.11"
                "08hdl7mkll7pz8whg869h58c1r9y7in0w0pk8fm24qc77k0b39y2"))

(define rust-winapi-x86-64-pc-windows-gnu-0.4.0
  (crate-source "winapi-x86_64-pc-windows-gnu" "0.4.0"
                "0gqq64czqb64kskjryj8isp62m2sgvx25yyj3kpc2myh85w24bki"))

(define rust-windows-0.62.2
  (crate-source "windows" "0.62.2"
                "10457l9ihrbw8j79z2v4plyjxkf6xvb5npd0lqwmkh702gpaszsj"))

(define rust-windows-collections-0.3.2
  (crate-source "windows-collections" "0.3.2"
                "0436rjbkqn3j9m2v2lcmwwk0l3n2r57yvqb7fcy4m8d8y5ddkci3"))

(define rust-windows-core-0.62.2
  (crate-source "windows-core" "0.62.2"
                "1swxpv1a8qvn3bkxv8cn663238h2jccq35ff3nsj61jdsca3ms5q"))

(define rust-windows-future-0.3.2
  (crate-source "windows-future" "0.3.2"
                "1jq5qs2dwzf6rl60f8gr49z2mifxsrdh4y4yfdws467ya41gkmp1"))

(define rust-windows-implement-0.60.2
  (crate-source "windows-implement" "0.60.2"
                "1psxhmklzcf3wjs4b8qb42qb6znvc142cb5pa74rsyxm1822wgh5"))

(define rust-windows-interface-0.59.3
  (crate-source "windows-interface" "0.59.3"
                "0n73cwrn4247d0axrk7gjp08p34x1723483jxjxjdfkh4m56qc9z"))

(define rust-windows-link-0.2.1
  (crate-source "windows-link" "0.2.1"
                "1rag186yfr3xx7piv5rg8b6im2dwcf8zldiflvb22xbzwli5507h"))

(define rust-windows-numerics-0.3.1
  (crate-source "windows-numerics" "0.3.1"
                "09hgbg8pf89r4090yyhh9q29ppi7yyxkgmga9ascshy19a240bkf"))

(define rust-windows-result-0.4.1
  (crate-source "windows-result" "0.4.1"
                "1d9yhmrmmfqh56zlj751s5wfm9a2aa7az9rd7nn5027nxa4zm0bp"))

(define rust-windows-strings-0.5.1
  (crate-source "windows-strings" "0.5.1"
                "14bhng9jqv4fyl7lqjz3az7vzh8pw0w4am49fsqgcz67d67x0dvq"))

(define rust-windows-sys-0.45.0
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "windows-sys" "0.45.0"
                "1l36bcqm4g89pknfp8r9rl1w4bn017q6a8qlx8viv0xjxzjkna3m"))

(define rust-windows-sys-0.52.0
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "windows-sys" "0.52.0"
                "0gd3v4ji88490zgb6b5mq5zgbvwv7zx1ibn8v3x83rwcdbryaar8"))

(define rust-windows-sys-0.61.2
  ;; TODO REVIEW: Check bundled sources.
  (crate-source "windows-sys" "0.61.2"
                "1z7k3y9b6b5h52kid57lvmvm05362zv1v8w0gc7xyv5xphlp44xf"))

(define rust-windows-targets-0.42.2
  (crate-source "windows-targets" "0.42.2"
                "0wfhnib2fisxlx8c507dbmh97kgij4r6kcxdi0f9nk6l1k080lcf"))

(define rust-windows-targets-0.52.6
  (crate-source "windows-targets" "0.52.6"
                "0wwrx625nwlfp7k93r2rra568gad1mwd888h1jwnl0vfg5r4ywlv"))

(define rust-windows-threading-0.2.1
  (crate-source "windows-threading" "0.2.1"
                "0dsvsy33vxs0153z4n39sqkzx382cjjkrd46rb3z3zfak5dvsj9r"))

(define rust-windows-aarch64-gnullvm-0.42.2
  (crate-source "windows_aarch64_gnullvm" "0.42.2"
                "1y4q0qmvl0lvp7syxvfykafvmwal5hrjb4fmv04bqs0bawc52yjr"))

(define rust-windows-aarch64-gnullvm-0.52.6
  (crate-source "windows_aarch64_gnullvm" "0.52.6"
                "1lrcq38cr2arvmz19v32qaggvj8bh1640mdm9c2fr877h0hn591j"))

(define rust-windows-aarch64-msvc-0.42.2
  (crate-source "windows_aarch64_msvc" "0.42.2"
                "0hsdikjl5sa1fva5qskpwlxzpc5q9l909fpl1w6yy1hglrj8i3p0"))

(define rust-windows-aarch64-msvc-0.52.6
  (crate-source "windows_aarch64_msvc" "0.52.6"
                "0sfl0nysnz32yyfh773hpi49b1q700ah6y7sacmjbqjjn5xjmv09"))

(define rust-windows-i686-gnu-0.42.2
  (crate-source "windows_i686_gnu" "0.42.2"
                "0kx866dfrby88lqs9v1vgmrkk1z6af9lhaghh5maj7d4imyr47f6"))

(define rust-windows-i686-gnu-0.52.6
  (crate-source "windows_i686_gnu" "0.52.6"
                "02zspglbykh1jh9pi7gn8g1f97jh1rrccni9ivmrfbl0mgamm6wf"))

(define rust-windows-i686-gnullvm-0.52.6
  (crate-source "windows_i686_gnullvm" "0.52.6"
                "0rpdx1537mw6slcpqa0rm3qixmsb79nbhqy5fsm3q2q9ik9m5vhf"))

(define rust-windows-i686-msvc-0.42.2
  (crate-source "windows_i686_msvc" "0.42.2"
                "0q0h9m2aq1pygc199pa5jgc952qhcnf0zn688454i7v4xjv41n24"))

(define rust-windows-i686-msvc-0.52.6
  (crate-source "windows_i686_msvc" "0.52.6"
                "0rkcqmp4zzmfvrrrx01260q3xkpzi6fzi2x2pgdcdry50ny4h294"))

(define rust-windows-x86-64-gnu-0.42.2
  (crate-source "windows_x86_64_gnu" "0.42.2"
                "0dnbf2xnp3xrvy8v9mgs3var4zq9v9yh9kv79035rdgyp2w15scd"))

(define rust-windows-x86-64-gnu-0.52.6
  (crate-source "windows_x86_64_gnu" "0.52.6"
                "0y0sifqcb56a56mvn7xjgs8g43p33mfqkd8wj1yhrgxzma05qyhl"))

(define rust-windows-x86-64-gnullvm-0.42.2
  (crate-source "windows_x86_64_gnullvm" "0.42.2"
                "18wl9r8qbsl475j39zvawlidp1bsbinliwfymr43fibdld31pm16"))

(define rust-windows-x86-64-gnullvm-0.52.6
  (crate-source "windows_x86_64_gnullvm" "0.52.6"
                "03gda7zjx1qh8k9nnlgb7m3w3s1xkysg55hkd1wjch8pqhyv5m94"))

(define rust-windows-x86-64-msvc-0.42.2
  (crate-source "windows_x86_64_msvc" "0.42.2"
                "1w5r0q0yzx827d10dpjza2ww0j8iajqhmb54s735hhaj66imvv4s"))

(define rust-windows-x86-64-msvc-0.52.6
  (crate-source "windows_x86_64_msvc" "0.52.6"
                "1v7rb5cibyzx8vak29pdrk8nx9hycsjs4w0jgms08qk49jl6v7sq"))

(define rust-winnow-1.0.4
  (crate-source "winnow" "1.0.4"
                "10fzxipa7lx16172p3aca9j60hzbqgjki2f95kqksd5qywcp7f93"))

(define rust-winreg-0.56.0
  (crate-source "winreg" "0.56.0"
                "046a5jpvc0yzr9c0wgik743k6yalr2f0bchy4c0nz7sazyh34vvx"))

(define rust-wit-bindgen-0.57.1
  (crate-source "wit-bindgen" "0.57.1"
                "0vjk2jb593ri9k1aq4iqs2si9mrw5q46wxnn78im7hm7hx799gqy"))

(define rust-yoke-0.8.3
  (crate-source "yoke" "0.8.3"
                "1xgyj6c2lxj2bp891ynmhws87c6z7yyv2li1v0ss9di40hxf57vh"))

(define rust-yoke-derive-0.8.4
  (crate-source "yoke-derive" "0.8.4"
                "0wbdvvdv9birwxrr9ynxj0k7as0f0ci7ihhck34yi09nvgibv3pc"))

(define rust-zerocopy-0.8.57
  (crate-source "zerocopy" "0.8.57"
                "0wr85plmrkz0nh5grbqap23l9ghqq4mq1ip4x759q23dyflh4lfk"))

(define rust-zerocopy-derive-0.8.57
  (crate-source "zerocopy-derive" "0.8.57"
                "1g5js10p1q1d7wn6b74wjvrjznv34x5cfxpj7jj8s9a4mgsh2v0l"))

(define rust-zerofrom-0.1.8
  (crate-source "zerofrom" "0.1.8"
                "0wjjdj7gdmd0iq91gzkxl7dlv0nhkk80l4bmdpzh3a1yh48mmh0f"))

(define rust-zerofrom-derive-0.1.8
  (crate-source "zerofrom-derive" "0.1.8"
                "0jhdy4p9c6ja3dynsdck14g2iilq8ai5ch6nsi455x67ys1lcnzp"))

(define rust-zeroize-1.9.0
  (crate-source "zeroize" "1.9.0"
                "0kpnij2v1ig6g2mhc0bnci0lrdfdhiq40afbc0fahajqc9jiag71"))

(define rust-zip-9.1.0
  (crate-source "zip" "9.1.0"
                "0167fmj70i225bf2gn3li98b4cwdj0sgqb7lwg74qb570c0b11i8"))

(define rust-zlib-rs-0.6.8
  (crate-source "zlib-rs" "0.6.8"
                "04j158293bx73kv5pj1i89ai411q7fxc9zwk3wkpqgb9gj7fas5j"))

(define rust-zmij-1.0.23
  (crate-source "zmij" "1.0.23"
                "06zwri21nnrl34rwinmvbciap8yk1mrl8qfg9pff7lgspc56sri9"))

(define rust-zrip-0.8.13
  (crate-source "zrip" "0.8.13"
                "1ix94s8r5wg0hkhxqbr92xzmnvcsz6bgi4pm0q06j9dq4vgrxxnz"))

(define rust-zrip-core-0.11.1
  (crate-source "zrip-core" "0.11.1"
                "1v3q07j8gf6csppg4siw3j4xgpg6jjlnsghi9aqwy4ykkqnxxxl0"))

(define rust-zrip-decode-0.8.11
  (crate-source "zrip-decode" "0.8.11"
                "1iz6ikhrlzlihjm5fax4d8qd27ip3mr5kil5dcinjbjnmgyvba2l"))

(define rust-zrip-encode-0.9.2
  (crate-source "zrip-encode" "0.9.2"
                "041fwgdp814zgxi0lg5cmrs7sqrp9mndvz71phvrxiv81sgdlkyp"))

(define rust-zune-core-0.5.3
  (crate-source "zune-core" "0.5.3"
                "12v5zdwcmjwzlfz61ajchzdaab75cxasqnmwf2hq929n8vypfqym"))

(define rust-zune-jpeg-0.5.15
  (crate-source "zune-jpeg" "0.5.15"
                "15kjpn6pywxlwb8w5irfd68x31wi3mb4y1da8bqh7havh5drvg17"))

(define rust-android-system-properties-0.1.6
  (crate-source "android_system_properties" "0.1.6"
                "1g3z4ga15a9022vbgi31qqyb7pgk23saq7xfarn6yslpr54ic8mf"))

(define rust-autocfg-1.5.1
  (crate-source "autocfg" "1.5.1"
                "0lqasy5i30flcgih1b50kvsk6z32g09r1q4ql7q81pj6228jy0zj"))

(define rust-bumpalo-3.20.3
  (crate-source "bumpalo" "3.20.3"
                "0jc6va3nwcqikm7chnpdv1s87my3gs2j7g1sc7g3k91brg3arxbj"))

(define rust-cc-1.5.1
  (crate-source "cc" "1.5.1"
                "0h70pg4050i16fp5v62wqxj0h8ajzvagrwz7bvdj33pfji8i8q7k"))

(define rust-cfg-if-1.0.5
  (crate-source "cfg-if" "1.0.5"
                "0026j56901nzjraap3da0a8njw42j66zcxnn6s2s9aa5bcblhxjf"))

(define rust-colorchoice-1.0.5
  (crate-source "colorchoice" "1.0.5"
                "0w75k89hw39p0mnnhlrwr23q50rza1yjki44qvh2mgrnj065a1qx"))

(define rust-crc32fast-1.5.2
  (crate-source "crc32fast" "1.5.2"
                "0y0f955n2hr5a8rd9nw9sr23nhjc42ddx3bjc47dnlmqssgpk9q1"))

(define rust-find-msvc-tools-0.1.14
  (crate-source "find-msvc-tools" "0.1.14"
                "112ljldlv150fpl8xr2jl5czg51k3kdfn6cy5fqdsvkl14sgpp5f"))

(define rust-iana-time-zone-0.1.65
  (crate-source "iana-time-zone" "0.1.65"
                "0w64khw5p8s4nzwcf36bwnsmqzf61vpwk9ca1920x82bk6nwj6z3"))

(define rust-libc-0.2.189
  (crate-source "libc" "0.2.189"
                "1whjfs375vlng2q6yrbzs73cvp5lm3w1n2gfqajb2vgf7zg3xbry"))

(define rust-log-0.4.34
  (crate-source "log" "0.4.34"
                "1ihkzn0m33ab79fcl4mkb04n5iwqzbxzyw7l7hazqkffaqzbvy7r"))

(define rust-rustversion-1.0.23
  (crate-source "rustversion" "1.0.23"
                "07z2a843fs80fawwflj9jwn49k9b0bd0dhhbvy0ar69vaxd72m6g"))

(define rust-rustysynth-1.3.6
  (crate-source "rustysynth" "1.3.6"
                "0f5snwg5gfbfspngj44ym96x43v28914dgyxpq1zrx9xjapr7jp3"))

(define rust-sha2-0.11.0
  (crate-source "sha2" "0.11.0"
                "1x15x22c5yf54ac0np5bfqnq5x0hdw4wqzpi48zwn94ma0bsfss4"))

(define rust-shlex-2.0.1
  (crate-source "shlex" "2.0.1"
                "1fjsll1cd7d2bcpdij9kd6w62rpbc7qqzvydvs021vsmr1cxvypq"))

(define rust-smallvec-1.16.2
  (crate-source "smallvec" "1.16.2"
                "13iai5hhwyp8z0pbn8r11q4j5956jaxhcbvvf2drm17f1q7myfgr"))

(define rust-thiserror-2.0.21
  (crate-source "thiserror" "2.0.21"
                "17hq1lh5dyr3bkc7zzjrbrp4qgkvhc48kgq1n5fdxkindaw2rr89"))

(define rust-thiserror-impl-2.0.21
  (crate-source "thiserror-impl" "2.0.21"
                "0945n8agp7kg6n6b35yyjb4g5xv2q22vrw15h6jj1nw76a99flgy"))

(define rust-tokio-1.53.1
  (crate-source "tokio" "1.53.1"
                "1v8b3b45pkpbibls75yniqbvx5dlks2708141ljni5mnf6lawb10"))

(define rust-typed-path-0.12.3
  (crate-source "typed-path" "0.12.3"
                "03k051dafrnyg3lbm4c85zg0mpfhbn6l9aq4ryq8yyy8h2dzha4f"))

(define rust-unicode-ident-1.0.26
  (crate-source "unicode-ident" "1.0.26"
                "0m3915ipi4zz7isncf5k1dz47ys0nq9j7l4l2n2rm03zaxwg8ifj"))

(define rust-zerocopy-0.8.63
  (crate-source "zerocopy" "0.8.63"
                "1n1fm40mq4adw83hvn56j6rhnph0lldccx11jq01l6863f7izzp5"))

(define rust-zerocopy-derive-0.8.63
  (crate-source "zerocopy-derive" "0.8.63"
                "0zqc4g3yf378dkbsr68h1jjx3n0d4k4zvnxf83bv8gr9hfnd6fl6"))

(define rust-zip-9.0.4
  (crate-source "zip" "9.0.4"
                "08nwkmhl2ayrnw7vk8al3fxx88vbx0a2hwnjhfgz8kd58x5i2m59"))

(define-cargo-inputs lookup-cargo-inputs
  (rust-dos =>
    (list
      rust-ab-glyph-rasterizer-0.1.10
      rust-adler2-2.0.1
      rust-aho-corasick-1.1.5
      rust-alloc-no-stdlib-2.0.4
      rust-alloc-stdlib-0.2.4
      rust-alloca-0.4.0
      rust-alsa-0.11.0
      rust-alsa-sys-0.4.0
      rust-android-build-0.1.4
      rust-android-system-properties-0.1.5
      rust-anes-0.1.6
      rust-anstream-1.0.0
      rust-anstyle-1.0.14
      rust-anstyle-parse-1.0.0
      rust-anstyle-query-1.1.5
      rust-anstyle-wincon-3.0.11
      rust-arrayvec-0.7.8
      rust-ash-0.38.0+1.3.281
      rust-atomic-waker-1.1.2
      rust-autocfg-1.5.0
      rust-axum-0.8.9
      rust-axum-core-0.5.6
      rust-base64-0.22.1
      rust-base64-0.23.1
      rust-bitflags-1.3.2
      rust-bitflags-2.13.2
      rust-bitreader-0.3.11
      rust-block-buffer-0.10.4
      rust-block-buffer-0.12.1
      rust-block2-0.6.2
      rust-brotli-8.0.4
      rust-brotli-decompressor-5.0.3
      rust-bumpalo-3.19.1
      rust-bytemuck-1.25.2
      rust-bytemuck-derive-1.12.1
      rust-byteorder-1.5.0
      rust-byteorder-lite-0.1.0
      rust-bytes-1.12.1
      rust-bzip2-0.6.1
      rust-cast-0.3.0
      rust-cc-1.2.50
      rust-cesu8-1.1.0
      rust-cfb-0.16.0
      rust-cfg-if-1.0.4
      rust-cfg-aliases-0.2.2
      rust-chd-0.4.0
      rust-chrono-0.4.45
      rust-ciborium-0.2.2
      rust-ciborium-io-0.2.2
      rust-ciborium-ll-0.2.2
      rust-clap-4.6.7
      rust-clap-builder-4.6.7
      rust-clap-derive-4.6.7
      rust-clap-lex-1.1.1
      rust-claxon-0.4.3
      rust-cmov-0.5.4
      rust-color-0.3.3
      rust-color-quant-1.1.0
      rust-colorchoice-1.0.4
      rust-combine-4.6.8
      rust-const-oid-0.10.2
      rust-core-foundation-0.10.1
      rust-core-foundation-sys-0.8.7
      rust-coremidi-0.9.2
      rust-coremidi-sys-3.2.1
      rust-cpufeatures-0.2.17
      rust-cpufeatures-0.3.1
      rust-crc-3.4.0
      rust-crc-catalog-2.5.0
      rust-crc32fast-1.5.3
      rust-criterion-0.8.2
      rust-criterion-plot-0.8.2
      rust-crunchy-0.2.4
      rust-crypto-common-0.1.7
      rust-crypto-common-0.2.2
      rust-ctutils-0.4.2
      rust-data-encoding-2.11.1
      rust-defmt-1.1.1
      rust-defmt-macros-1.1.1
      rust-defmt-parser-1.0.0
      rust-digest-0.10.7
      rust-digest-0.11.3
      rust-dirs-7.0.0
      rust-dirs-sys-0.5.0
      rust-dlopen2-0.9.0
      rust-dynasm-5.1.0
      rust-dynasmrt-5.1.0
      rust-either-1.19.0
      rust-embed-resource-3.0.12
      rust-equivalent-1.0.2
      rust-euclid-0.22.14
      rust-extended-0.1.0
      rust-fastrand-2.5.0
      rust-fdeflate-0.3.7
      rust-fearless-simd-0.7.0
      rust-fearless-simd-1.1.0
      rust-find-msvc-tools-0.1.5
      rust-flate2-1.1.10
      rust-fnv-1.0.7
      rust-foldhash-0.2.0
      rust-font-types-0.12.7
      rust-form-urlencoded-1.2.2
      rust-futures-channel-0.3.34
      rust-futures-core-0.3.34
      rust-futures-sink-0.3.34
      rust-futures-task-0.3.34
      rust-futures-util-0.3.34
      rust-generic-array-0.14.7
      rust-getrandom-0.2.17
      rust-getrandom-0.3.4
      rust-getrandom-0.4.3
      rust-gif-0.14.2
      rust-glam-0.30.10
      rust-glifo-0.4.0
      rust-glob-0.3.4
      rust-glow-0.18.0
      rust-gltf-1.4.1
      rust-gltf-derive-1.4.1
      rust-gltf-json-1.4.1
      rust-guillotiere-0.7.0
      rust-half-2.7.1
      rust-hash32-0.3.1
      rust-hashbrown-0.17.1
      rust-hayro-0.8.0
      rust-hayro-ccitt-0.4.0
      rust-hayro-cmap-0.1.0
      rust-hayro-interpret-0.8.0
      rust-hayro-jbig2-0.3.1
      rust-hayro-jpeg2000-0.4.1
      rust-hayro-postscript-0.1.0
      rust-hayro-syntax-0.8.0
      rust-heapless-0.9.3
      rust-heck-0.5.0
      rust-hmac-0.13.0
      rust-http-1.5.0
      rust-http-body-1.1.0
      rust-http-body-util-0.1.5
      rust-httparse-1.10.1
      rust-httpdate-1.0.3
      rust-hybrid-array-0.4.15
      rust-hyper-1.11.1
      rust-hyper-util-0.1.20
      rust-iana-time-zone-0.1.64
      rust-iana-time-zone-haiku-0.1.2
      rust-iced-x86-1.21.0
      rust-image-0.25.10
      rust-indexmap-2.14.2
      rust-inflections-1.1.1
      rust-is-terminal-polyfill-1.70.2
      rust-itertools-0.13.0
      rust-itoa-1.0.18
      rust-java-locator-0.1.9
      rust-jni-0.21.1
      rust-jni-min-helper-0.3.4
      rust-jni-sys-0.3.1
      rust-jni-sys-0.4.1
      rust-jni-sys-macros-0.4.1
      rust-jpeg-decoder-0.3.2
      rust-js-sys-0.3.106
      rust-kurbo-0.13.1
      rust-lazy-static-1.5.0
      rust-libbz2-rs-sys-0.2.5
      rust-libc-0.2.191
      rust-libloading-0.7.4
      rust-libloading-0.8.9
      rust-libloading-0.9.0
      rust-libredox-0.1.25
      rust-linebender-resource-handle-0.1.1
      rust-lock-api-0.4.14
      rust-log-0.4.29
      rust-lzma-rust2-0.22.0
      rust-lzma-rust2-0.23.0
      rust-managed-0.8.0
      rust-matchit-0.8.4
      rust-md-5-0.11.0
      rust-memchr-2.8.3
      rust-memmap2-0.9.11
      rust-midir-0.11.1
      rust-mime-0.3.17
      rust-miniz-oxide-0.8.9
      rust-miniz-oxide-0.9.1
      rust-mio-1.2.3
      rust-moxcms-0.8.1
      rust-ndk-context-0.1.1
      rust-nix-0.31.3
      rust-num-complex-0.4.6
      rust-num-derive-0.4.2
      rust-num-traits-0.2.19
      rust-objc2-0.6.4
      rust-objc2-encode-4.1.0
      rust-once-cell-1.21.4
      rust-once-cell-polyfill-1.70.2
      rust-oorandom-11.1.5
      rust-openxr-0.22.0
      rust-openxr-sys-0.14.0
      rust-option-ext-0.2.0
      rust-oxideav-cinepak-0.0.3
      rust-oxideav-core-0.1.42
      rust-oxideav-indeo-0.0.5
      rust-oxideav-mp2-0.0.10
      rust-oxideav-mpeg12video-0.0.13
      rust-page-size-0.6.0
      rust-parking-lot-0.12.5
      rust-parking-lot-core-0.9.12
      rust-peniko-0.6.1
      rust-percent-encoding-2.3.2
      rust-phf-0.13.1
      rust-phf-generator-0.13.1
      rust-phf-macros-0.13.1
      rust-phf-shared-0.13.1
      rust-pic-scale-0.7.12
      rust-pin-project-lite-0.2.17
      rust-pkg-config-0.3.34
      rust-png-0.18.1
      rust-polycool-0.4.0
      rust-ppmd-rust-1.5.0
      rust-ppv-lite86-0.2.21
      rust-proc-macro-error-attr3-3.1.1
      rust-proc-macro-error3-3.1.1
      rust-proc-macro2-1.0.107
      rust-process-path-0.1.4
      rust-pxfm-0.1.30
      rust-quote-1.0.47
      rust-r-efi-5.3.0
      rust-r-efi-6.0.0
      rust-rand-0.9.5
      rust-rand-chacha-0.9.0
      rust-rand-core-0.9.5
      rust-read-fonts-0.41.0
      rust-read-fonts-0.43.3
      rust-redox-syscall-0.5.18
      rust-redox-users-0.5.3
      rust-regex-1.13.1
      rust-regex-automata-0.4.18
      rust-regex-lite-0.1.9
      rust-regex-syntax-0.8.11
      rust-ring-0.17.14
      rust-rustc-hash-2.1.3
      rust-rustc-version-0.4.1
      rust-rustls-0.23.46
      rust-rustls-pki-types-1.15.1
      rust-rustls-webpki-0.103.15
      rust-rustversion-1.0.22
      rust-rustysynth-1.3.8
      rust-ryu-1.0.23
      rust-same-file-1.0.6
      rust-scopeguard-1.2.0
      rust-sdl3-0.22.0
      rust-sdl3-sys-0.7.3+SDL-3.4.20
      rust-semver-1.0.28
      rust-serde-1.0.229
      rust-serde-core-1.0.229
      rust-serde-derive-1.0.229
      rust-serde-json-1.0.151
      rust-serde-path-to-error-0.1.20
      rust-serde-spanned-1.1.2
      rust-serde-urlencoded-0.7.1
      rust-sevenz-rust2-0.24.1
      rust-sha1-0.10.7
      rust-sha2-0.11.1
      rust-shlex-1.3.0
      rust-simd-adler32-0.3.10
      rust-siphasher-1.0.4
      rust-skrifa-0.44.0
      rust-skrifa-0.46.2
      rust-slab-0.4.12
      rust-slotmap-1.1.1
      rust-smallvec-1.16.1
      rust-smoltcp-0.14.0
      rust-socket2-0.6.5
      rust-stable-deref-trait-1.2.1
      rust-strsim-0.11.1
      rust-subtle-2.6.1
      rust-symphonia-0.6.1
      rust-symphonia-bundle-flac-0.6.1
      rust-symphonia-bundle-mp3-0.6.1
      rust-symphonia-codec-pcm-0.6.1
      rust-symphonia-codec-vorbis-0.6.1
      rust-symphonia-common-0.6.1
      rust-symphonia-core-0.6.1
      rust-symphonia-format-ogg-0.6.1
      rust-symphonia-format-riff-0.6.1
      rust-symphonia-metadata-0.6.1
      rust-syn-2.0.119
      rust-syn-3.0.6
      rust-sync-wrapper-1.0.2
      rust-synstructure-0.14.0
      rust-text-io-0.1.13
      rust-thiserror-1.0.69
      rust-thiserror-2.0.20
      rust-thiserror-impl-1.0.69
      rust-thiserror-impl-2.0.20
      rust-tinytemplate-1.2.1
      rust-tokio-1.54.1
      rust-tokio-macros-2.7.2
      rust-tokio-tungstenite-0.29.0
      rust-toml-1.1.8+spec-1.1.0
      rust-toml-datetime-1.1.2+spec-1.1.0
      rust-toml-parser-1.1.5+spec-1.1.0
      rust-toml-writer-1.1.3+spec-1.1.0
      rust-tower-0.5.3
      rust-tower-layer-0.3.3
      rust-tower-service-0.3.3
      rust-tracing-0.1.44
      rust-tracing-core-0.1.36
      rust-tungstenite-0.29.0
      rust-typed-path-0.13.0
      rust-typenum-1.20.1
      rust-unicode-ident-1.0.22
      rust-untrusted-0.9.0
      rust-ureq-3.5.0
      rust-ureq-proto-0.6.5
      rust-utf8-zero-0.8.1
      rust-utf8parse-0.2.2
      rust-uuid-1.29.3
      rust-vcpkg-0.2.15
      rust-vello-common-0.3.0
      rust-vello-cpu-0.3.0
      rust-version-check-0.9.5
      rust-vswhom-0.1.0
      rust-vswhom-sys-0.1.3
      rust-walkdir-2.5.0
      rust-wasi-0.11.1+wasi-snapshot-preview1
      rust-wasip2-1.0.4+wasi-0.2.12
      rust-wasm-bindgen-0.2.129
      rust-wasm-bindgen-macro-0.2.129
      rust-wasm-bindgen-macro-support-0.2.129
      rust-wasm-bindgen-shared-0.2.129
      rust-web-sys-0.3.106
      rust-web-time-1.1.0
      rust-webpki-roots-1.0.11
      rust-weezl-0.1.12
      rust-winapi-0.3.9
      rust-winapi-i686-pc-windows-gnu-0.4.0
      rust-winapi-util-0.1.11
      rust-winapi-x86-64-pc-windows-gnu-0.4.0
      rust-windows-0.62.2
      rust-windows-collections-0.3.2
      rust-windows-core-0.62.2
      rust-windows-future-0.3.2
      rust-windows-implement-0.60.2
      rust-windows-interface-0.59.3
      rust-windows-link-0.2.1
      rust-windows-numerics-0.3.1
      rust-windows-result-0.4.1
      rust-windows-strings-0.5.1
      rust-windows-sys-0.45.0
      rust-windows-sys-0.52.0
      rust-windows-sys-0.61.2
      rust-windows-targets-0.42.2
      rust-windows-targets-0.52.6
      rust-windows-threading-0.2.1
      rust-windows-aarch64-gnullvm-0.42.2
      rust-windows-aarch64-gnullvm-0.52.6
      rust-windows-aarch64-msvc-0.42.2
      rust-windows-aarch64-msvc-0.52.6
      rust-windows-i686-gnu-0.42.2
      rust-windows-i686-gnu-0.52.6
      rust-windows-i686-gnullvm-0.52.6
      rust-windows-i686-msvc-0.42.2
      rust-windows-i686-msvc-0.52.6
      rust-windows-x86-64-gnu-0.42.2
      rust-windows-x86-64-gnu-0.52.6
      rust-windows-x86-64-gnullvm-0.42.2
      rust-windows-x86-64-gnullvm-0.52.6
      rust-windows-x86-64-msvc-0.42.2
      rust-windows-x86-64-msvc-0.52.6
      rust-winnow-1.0.4
      rust-winreg-0.56.0
      rust-wit-bindgen-0.57.1
      rust-yoke-0.8.3
      rust-yoke-derive-0.8.4
      rust-zerocopy-0.8.57
      rust-zerocopy-derive-0.8.57
      rust-zerofrom-0.1.8
      rust-zerofrom-derive-0.1.8
      rust-zeroize-1.9.0
      rust-zip-9.1.0
      rust-zlib-rs-0.6.8
      rust-zmij-1.0.23
      rust-zrip-0.8.13
      rust-zrip-core-0.11.1
      rust-zrip-decode-0.8.11
      rust-zrip-encode-0.9.2
      rust-zune-core-0.5.3
      rust-zune-jpeg-0.5.15
      ))
  (rust-dos-libretro =>
    (list
      rust-ab-glyph-rasterizer-0.1.10
      rust-adler2-2.0.1
      rust-alloc-no-stdlib-2.0.4
      rust-alloc-stdlib-0.2.4
      rust-android-system-properties-0.1.6
      rust-anstream-1.0.0
      rust-anstyle-1.0.14
      rust-anstyle-parse-1.0.0
      rust-anstyle-query-1.1.5
      rust-anstyle-wincon-3.0.11
      rust-arrayvec-0.7.8
      rust-autocfg-1.5.1
      rust-base64-0.23.1
      rust-bitflags-1.3.2
      rust-bitflags-2.13.2
      rust-bitreader-0.3.11
      rust-block-buffer-0.12.1
      rust-brotli-8.0.4
      rust-brotli-decompressor-5.0.3
      rust-bumpalo-3.20.3
      rust-bytemuck-1.25.2
      rust-bytemuck-derive-1.12.1
      rust-byteorder-1.5.0
      rust-byteorder-lite-0.1.0
      rust-bytes-1.12.1
      rust-bzip2-0.6.1
      rust-cc-1.5.1
      rust-cfb-0.16.0
      rust-cfg-if-1.0.5
      rust-cfg-aliases-0.2.2
      rust-chd-0.4.0
      rust-chrono-0.4.45
      rust-clap-4.6.7
      rust-clap-builder-4.6.7
      rust-clap-derive-4.6.7
      rust-clap-lex-1.1.1
      rust-claxon-0.4.3
      rust-cmov-0.5.4
      rust-color-0.3.3
      rust-color-quant-1.1.0
      rust-colorchoice-1.0.5
      rust-const-oid-0.10.2
      rust-core-foundation-sys-0.8.7
      rust-cpufeatures-0.3.1
      rust-crc-3.4.0
      rust-crc-catalog-2.5.0
      rust-crc32fast-1.5.2
      rust-crypto-common-0.2.2
      rust-ctutils-0.4.2
      rust-defmt-1.1.1
      rust-defmt-macros-1.1.1
      rust-defmt-parser-1.0.0
      rust-digest-0.11.3
      rust-dirs-7.0.0
      rust-dirs-sys-0.5.0
      rust-dynasm-5.1.0
      rust-dynasmrt-5.1.0
      rust-embed-resource-3.0.12
      rust-equivalent-1.0.2
      rust-euclid-0.22.14
      rust-extended-0.1.0
      rust-fastrand-2.5.0
      rust-fdeflate-0.3.7
      rust-fearless-simd-0.7.0
      rust-fearless-simd-1.1.0
      rust-find-msvc-tools-0.1.14
      rust-flate2-1.1.10
      rust-fnv-1.0.7
      rust-foldhash-0.2.0
      rust-font-types-0.12.7
      rust-futures-core-0.3.34
      rust-futures-task-0.3.34
      rust-futures-util-0.3.34
      rust-getrandom-0.3.4
      rust-gif-0.14.2
      rust-glifo-0.4.0
      rust-glow-0.18.0
      rust-guillotiere-0.7.0
      rust-hash32-0.3.1
      rust-hashbrown-0.17.1
      rust-hayro-0.8.0
      rust-hayro-ccitt-0.4.0
      rust-hayro-cmap-0.1.0
      rust-hayro-interpret-0.8.0
      rust-hayro-jbig2-0.3.1
      rust-hayro-jpeg2000-0.4.1
      rust-hayro-postscript-0.1.0
      rust-hayro-syntax-0.8.0
      rust-heapless-0.9.3
      rust-heck-0.5.0
      rust-hmac-0.13.0
      rust-hybrid-array-0.4.15
      rust-iana-time-zone-0.1.65
      rust-iana-time-zone-haiku-0.1.2
      rust-iced-x86-1.21.0
      rust-image-0.25.10
      rust-indexmap-2.14.2
      rust-is-terminal-polyfill-1.70.2
      rust-itoa-1.0.18
      rust-jpeg-decoder-0.3.2
      rust-js-sys-0.3.106
      rust-kurbo-0.13.1
      rust-lazy-static-1.5.0
      rust-libbz2-rs-sys-0.2.5
      rust-libc-0.2.189
      rust-libloading-0.9.0
      rust-libredox-0.1.25
      rust-linebender-resource-handle-0.1.1
      rust-log-0.4.34
      rust-lzma-rust2-0.22.0
      rust-lzma-rust2-0.23.0
      rust-managed-0.8.0
      rust-md-5-0.11.0
      rust-memchr-2.8.3
      rust-memmap2-0.9.11
      rust-miniz-oxide-0.8.9
      rust-miniz-oxide-0.9.1
      rust-mio-1.2.3
      rust-moxcms-0.8.1
      rust-nix-0.31.3
      rust-num-complex-0.4.6
      rust-num-derive-0.4.2
      rust-num-traits-0.2.19
      rust-once-cell-1.21.4
      rust-once-cell-polyfill-1.70.2
      rust-option-ext-0.2.0
      rust-oxideav-core-0.1.42
      rust-oxideav-indeo-0.0.5
      rust-oxideav-mp2-0.0.10
      rust-oxideav-mpeg12video-0.0.13
      rust-peniko-0.6.1
      rust-phf-0.13.1
      rust-phf-generator-0.13.1
      rust-phf-macros-0.13.1
      rust-phf-shared-0.13.1
      rust-pic-scale-0.7.12
      rust-pin-project-lite-0.2.17
      rust-png-0.18.1
      rust-polycool-0.4.0
      rust-ppmd-rust-1.5.0
      rust-proc-macro-error-attr3-3.1.1
      rust-proc-macro-error3-3.1.1
      rust-proc-macro2-1.0.107
      rust-pxfm-0.1.30
      rust-quote-1.0.47
      rust-r-efi-5.3.0
      rust-read-fonts-0.41.0
      rust-read-fonts-0.43.3
      rust-redox-users-0.5.3
      rust-regex-lite-0.1.9
      rust-rustc-hash-2.1.3
      rust-rustc-version-0.4.1
      rust-rustversion-1.0.23
      rust-rustysynth-1.3.6
      rust-semver-1.0.28
      rust-serde-1.0.229
      rust-serde-core-1.0.229
      rust-serde-derive-1.0.229
      rust-serde-json-1.0.151
      rust-serde-spanned-1.1.2
      rust-sevenz-rust2-0.24.1
      rust-sha2-0.11.0
      rust-shlex-2.0.1
      rust-simd-adler32-0.3.10
      rust-siphasher-1.0.4
      rust-skrifa-0.44.0
      rust-skrifa-0.46.2
      rust-slab-0.4.12
      rust-slotmap-1.1.1
      rust-smallvec-1.16.2
      rust-smoltcp-0.14.0
      rust-socket2-0.6.5
      rust-stable-deref-trait-1.2.1
      rust-strsim-0.11.1
      rust-symphonia-0.6.1
      rust-symphonia-bundle-flac-0.6.1
      rust-symphonia-bundle-mp3-0.6.1
      rust-symphonia-codec-pcm-0.6.1
      rust-symphonia-codec-vorbis-0.6.1
      rust-symphonia-common-0.6.1
      rust-symphonia-core-0.6.1
      rust-symphonia-format-ogg-0.6.1
      rust-symphonia-format-riff-0.6.1
      rust-symphonia-metadata-0.6.1
      rust-syn-2.0.119
      rust-syn-3.0.6
      rust-synstructure-0.14.0
      rust-text-io-0.1.13
      rust-thiserror-2.0.21
      rust-thiserror-impl-2.0.21
      rust-tokio-1.53.1
      rust-tokio-macros-2.7.2
      rust-toml-1.1.8+spec-1.1.0
      rust-toml-datetime-1.1.2+spec-1.1.0
      rust-toml-parser-1.1.5+spec-1.1.0
      rust-toml-writer-1.1.3+spec-1.1.0
      rust-typed-path-0.12.3
      rust-typenum-1.20.1
      rust-unicode-ident-1.0.26
      rust-utf8parse-0.2.2
      rust-uuid-1.29.3
      rust-vello-common-0.3.0
      rust-vello-cpu-0.3.0
      rust-version-check-0.9.5
      rust-vswhom-0.1.0
      rust-vswhom-sys-0.1.3
      rust-wasi-0.11.1+wasi-snapshot-preview1
      rust-wasip2-1.0.4+wasi-0.2.12
      rust-wasm-bindgen-0.2.129
      rust-wasm-bindgen-macro-0.2.129
      rust-wasm-bindgen-macro-support-0.2.129
      rust-wasm-bindgen-shared-0.2.129
      rust-web-sys-0.3.106
      rust-web-time-1.1.0
      rust-weezl-0.1.12
      rust-windows-core-0.62.2
      rust-windows-implement-0.60.2
      rust-windows-interface-0.59.3
      rust-windows-link-0.2.1
      rust-windows-result-0.4.1
      rust-windows-strings-0.5.1
      rust-windows-sys-0.61.2
      rust-winnow-1.0.4
      rust-winreg-0.56.0
      rust-wit-bindgen-0.57.1
      rust-yoke-0.8.3
      rust-yoke-derive-0.8.4
      rust-zerocopy-0.8.63
      rust-zerocopy-derive-0.8.63
      rust-zerofrom-0.1.8
      rust-zerofrom-derive-0.1.8
      rust-zip-9.0.4
      rust-zlib-rs-0.6.8
      rust-zmij-1.0.23
      rust-zrip-0.8.13
      rust-zrip-core-0.11.1
      rust-zrip-decode-0.8.11
      rust-zrip-encode-0.9.2
      rust-zune-core-0.5.3
      rust-zune-jpeg-0.5.15
      )))
;; rust-dos crate sources (crates.io lockfile import):1 ends here
