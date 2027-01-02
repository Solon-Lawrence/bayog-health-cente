SET SQL_MODE = "NO_AUTO_VALUE_ON_ZERO";
START TRANSACTION;
SET time_zone = "+00:00";

/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;
/*!40101 SET @OLD_CHARACTER_SET_RESULTS=@@CHARACTER_SET_RESULTS */;
/*!40101 SET @OLD_COLLATION_CONNECTION=@@COLLATION_CONNECTION */;
/*!40101 SET NAMES utf8mb4 */;

--
-- Database: `bayog_health`
--
CREATE DATABASE IF NOT EXISTS `bayog_health` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
USE `bayog_health`;

-- --------------------------------------------------------

--
-- Table structure for table `households`
--

CREATE TABLE `households` (
  `id` int(11) NOT NULL,
  `household_no` varchar(30) NOT NULL,
  `head_name` varchar(100) NOT NULL,
  `address` varchar(150) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

--
-- Dumping data for table `households`
--

INSERT INTO `households` (`id`, `household_no`, `head_name`, `address`) VALUES
(1, 'H-001', 'Dela Cruz, Juan', 'Purok 1, Brgy. Bayog'),
(2, 'H-002', 'Santos, Maria', 'Purok 2, Brgy. Bayog'),
(3, 'H-003', 'Reyes, Pedro', 'Purok 3, Brgy. Bayog');

-- --------------------------------------------------------

--
-- Table structure for table `notices`
--

CREATE TABLE `notices` (
  `id` int(11) NOT NULL,
  `schedule_id` int(11) NOT NULL,
  `household_id` int(11) DEFAULT NULL,
  `patient_id` int(11) DEFAULT NULL,
  `received` tinyint(1) NOT NULL DEFAULT 0,
  `email_sent` tinyint(1) NOT NULL DEFAULT 0,
  `emailed_at` datetime DEFAULT NULL,
  `email_status` varchar(20) NOT NULL DEFAULT 'Not Sent',
  `email_error` varchar(255) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

--
-- Dumping data for table `notices`
--

INSERT INTO `notices` (`id`, `schedule_id`, `household_id`, `patient_id`, `received`, `email_sent`, `emailed_at`, `email_status`, `email_error`) VALUES
(1, 1, 1, NULL, 1, 0, NULL, 'Not Sent', NULL),
(2, 1, 2, NULL, 0, 0, NULL, 'Not Sent', NULL),
(3, 1, 3, NULL, 0, 0, NULL, 'Not Sent', NULL);

-- --------------------------------------------------------

--
-- Table structure for table `patients`
--

CREATE TABLE `patients` (
  `id` int(11) NOT NULL,
  `household_id` int(11) DEFAULT NULL,
  `full_name` varchar(100) NOT NULL,
  `birthdate` date NOT NULL,
  `sex` varchar(10) NOT NULL,
  `contact` varchar(30) DEFAULT NULL,
  `address` varchar(150) DEFAULT NULL,
  `email` varchar(100) DEFAULT NULL,
  `verification_status` varchar(20) NOT NULL DEFAULT 'Verified',
  `priority_group` varchar(50) NOT NULL DEFAULT 'General',
  `allergies` varchar(255) DEFAULT NULL,
  `rejection_reason` varchar(255) DEFAULT NULL,
  `preferred_schedule_id` int(11) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

--
-- Dumping data for table `patients`
--

INSERT INTO `patients` (`id`, `household_id`, `full_name`, `birthdate`, `sex`, `contact`, `address`, `email`, `verification_status`, `priority_group`, `allergies`, `rejection_reason`, `preferred_schedule_id`) VALUES
(1, 1, 'Dela Cruz, Juan', '1990-04-15', 'Male', '09171234501', 'Purok 1, Brgy. Bayog', 'juan.delacruz@example.com', 'Verified', 'General', NULL, NULL, NULL),
(2, 2, 'Santos, Maria', '1994-08-22', 'Female', '09171234502', 'Purok 2, Brgy. Bayog', 'maria.santos@example.com', 'Verified', 'General', NULL, NULL, NULL),
(3, 3, 'Reyes, Pedro', '1958-11-09', 'Male', '09171234503', 'Purok 3, Brgy. Bayog', 'pedro.reyes@example.com', 'Verified', 'Senior Citizen', NULL, NULL, NULL),
(4, NULL, 'Garcia, Elena', '1999-02-18', 'Female', '09171234504', 'Purok 4, Brgy. Bayog', 'elena.garcia@example.com', 'Verified', 'General', NULL, NULL, NULL);

-- --------------------------------------------------------

--
-- Table structure for table `schedules`
--

CREATE TABLE `schedules` (
  `id` int(11) NOT NULL,
  `service` varchar(100) NOT NULL,
  `doctor` varchar(100) NOT NULL,
  `sched_date` date NOT NULL,
  `sched_time` time NOT NULL,
  `place` varchar(150) NOT NULL,
  `status` varchar(15) NOT NULL DEFAULT 'Active',
  `max_slots` int(11) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

--
-- Dumping data for table `schedules`
--

INSERT INTO `schedules` (`id`, `service`, `doctor`, `sched_date`, `sched_time`, `place`, `status`, `max_slots`) VALUES
(1, 'Free Dental Cleaning', 'Dr. Ramon Santos', CURDATE(), '13:00:00', 'Barangay Bayog Health Center', 'Active', NULL);

-- --------------------------------------------------------

--
-- Table structure for table `schedule_attendance`
--

CREATE TABLE `schedule_attendance` (
  `id` int(11) NOT NULL,
  `schedule_id` int(11) NOT NULL,
  `patient_id` int(11) NOT NULL,
  `queue_no` int(11) DEFAULT NULL,
  `status` varchar(20) NOT NULL DEFAULT 'Scheduled',
  `checked_in_at` datetime DEFAULT NULL,
  `completed_at` datetime DEFAULT NULL,
  `completed_by` varchar(100) DEFAULT NULL,
  `visit_id` int(11) DEFAULT NULL,
  `triage_bp` varchar(20) DEFAULT NULL,
  `triage_temperature` varchar(20) DEFAULT NULL,
  `triage_weight_kg` varchar(20) DEFAULT NULL,
  `triage_recorded_by` varchar(100) DEFAULT NULL,
  `triage_recorded_at` datetime DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

-- --------------------------------------------------------

--
-- Table structure for table `staff_codes`
--

CREATE TABLE `staff_codes` (
  `id` int(11) NOT NULL,
  `code` varchar(30) NOT NULL,
  `role` varchar(20) NOT NULL DEFAULT 'BHW',
  `is_used` tinyint(1) NOT NULL DEFAULT 0,
  `used_by` varchar(50) DEFAULT NULL,
  `created_at` datetime DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

-- --------------------------------------------------------

--
-- Table structure for table `users`
--

CREATE TABLE `users` (
  `id` int(11) NOT NULL,
  `username` varchar(50) NOT NULL,
  `password` varchar(255) NOT NULL,
  `full_name` varchar(100) NOT NULL,
  `email` varchar(100) DEFAULT NULL,
  `phone` varchar(20) DEFAULT NULL,
  `status` varchar(20) NOT NULL DEFAULT 'Active',
  `role` varchar(20) NOT NULL DEFAULT 'Staff',
  `archived_at` datetime DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

--
-- Dumping data for table `users`
--

INSERT INTO `users` (`id`, `username`, `password`, `full_name`, `email`, `phone`, `status`, `role`, `archived_at`) VALUES
(1, 'admin', '$2y$12$AiQEugISqLVAH/vFuWp3N.gZm5zgkQdq07VTT8TjF87Q/I0/BtXBG', 'Health Center Admin', 'admin@example.com', '09123456789', 'Active', 'Admin', NULL);

-- --------------------------------------------------------

--
-- Table structure for table `visits`
--

CREATE TABLE `visits` (
  `id` int(11) NOT NULL,
  `patient_id` int(11) NOT NULL,
  `visit_date` date NOT NULL,
  `reason` varchar(255) NOT NULL,
  `schedule_id` int(11) DEFAULT NULL,
  `attending_provider` varchar(100) DEFAULT NULL,
  `bp` varchar(20) DEFAULT NULL,
  `temperature` varchar(20) DEFAULT NULL,
  `weight_kg` varchar(20) DEFAULT NULL,
  `diagnosis` text DEFAULT NULL,
  `treatment` text DEFAULT NULL,
  `disposition` varchar(50) DEFAULT 'Treated & Discharged',
  `follow_up_date` date DEFAULT NULL,
  `followup_reminded_at` datetime DEFAULT NULL,
  `referral_details` varchar(255) DEFAULT NULL,
  `created_at` datetime DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

--
-- Dumping data for table `visits`
--

INSERT INTO `visits` (`id`, `patient_id`, `visit_date`, `reason`, `schedule_id`, `attending_provider`, `bp`, `temperature`, `weight_kg`, `diagnosis`, `treatment`, `disposition`, `follow_up_date`, `followup_reminded_at`, `referral_details`) VALUES
(1, 1, '2026-12-03', 'Routine BP & Wellness Check', NULL, 'Dr. Ramon Santos', '120/80', '36.7', '64.0', 'Normal blood pressure', 'Continue healthy diet', 'Treated & Discharged', NULL, NULL, NULL),
(2, 2, '2026-12-03', 'Minor Ankle Sprain Evaluation', NULL, 'Dr. Ramon Santos', '118/76', '36.6', '55.5', 'Mild right ankle sprain', 'Rest, cold compress', 'Treated & Discharged', NULL, NULL, NULL),
(3, 3, '2026-12-03', 'Senior Citizen BP Monitoring', NULL, 'Dr. Ramon Santos', '132/84', '36.8', '61.0', 'Pre-hypertension monitoring', 'Low-sodium diet advised', 'Treated & Discharged', NULL, NULL, NULL);

-- --------------------------------------------------------

--
-- Table structure for table `audit_logs`
--

CREATE TABLE `audit_logs` (
  `id` int(11) NOT NULL,
  `user_id` int(11) DEFAULT NULL,
  `username` varchar(50) DEFAULT NULL,
  `action` varchar(60) NOT NULL,
  `target_type` varchar(40) NOT NULL,
  `target_id` int(11) DEFAULT NULL,
  `details` text DEFAULT NULL,
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

-- --------------------------------------------------------

--
-- Table structure for table `password_reset_otps`
--

CREATE TABLE `password_reset_otps` (
  `id` int(11) NOT NULL,
  `token_hash` varchar(64) NOT NULL,
  `user_id` int(11) NOT NULL,
  `otp_hash` varchar(64) NOT NULL,
  `contact` varchar(100) NOT NULL,
  `expires_at` double NOT NULL,
  `attempts` int(11) NOT NULL DEFAULT 0,
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

--
-- Table structure for table `resident_inquiries`
--

CREATE TABLE IF NOT EXISTS `resident_inquiries` (
  `id` int(11) NOT NULL AUTO_INCREMENT,
  `full_name` varchar(100) NOT NULL,
  `purok` varchar(50) NOT NULL,
  `contact` varchar(100) NOT NULL,
  `category` varchar(60) NOT NULL,
  `message` text NOT NULL,
  `status` varchar(20) NOT NULL DEFAULT 'Open',
  `staff_notes` text DEFAULT NULL,
  `resolved_by` varchar(100) DEFAULT NULL,
  `resolved_at` datetime DEFAULT NULL,
  `created_at` datetime DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_inquiry_status` (`status`),
  KEY `idx_inquiry_created` (`created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;

--
-- Indexes for dumped tables
--

ALTER TABLE `households`
  ADD PRIMARY KEY (`id`),
  ADD UNIQUE KEY `household_no` (`household_no`);

ALTER TABLE `notices`
  ADD PRIMARY KEY (`id`),
  ADD UNIQUE KEY `schedule_id` (`schedule_id`,`household_id`),
  ADD UNIQUE KEY `uniq_notice_schedule_patient` (`schedule_id`,`patient_id`),
  ADD KEY `household_id` (`household_id`),
  ADD KEY `patient_id` (`patient_id`);

ALTER TABLE `patients`
  ADD PRIMARY KEY (`id`),
  ADD UNIQUE KEY `full_name` (`full_name`,`birthdate`),
  ADD KEY `household_id` (`household_id`);

ALTER TABLE `schedules`
  ADD PRIMARY KEY (`id`);

ALTER TABLE `schedule_attendance`
  ADD PRIMARY KEY (`id`),
  ADD UNIQUE KEY `uniq_schedule_patient` (`schedule_id`,`patient_id`),
  ADD KEY `idx_sa_schedule` (`schedule_id`),
  ADD KEY `idx_sa_patient` (`patient_id`),
  ADD KEY `idx_sa_visit` (`visit_id`);

ALTER TABLE `staff_codes`
  ADD PRIMARY KEY (`id`),
  ADD UNIQUE KEY `code` (`code`);

ALTER TABLE `users`
  ADD PRIMARY KEY (`id`),
  ADD UNIQUE KEY `username` (`username`),
  ADD UNIQUE KEY `unique_email` (`email`),
  ADD UNIQUE KEY `unique_phone` (`phone`);

ALTER TABLE `visits`
  ADD PRIMARY KEY (`id`),
  ADD KEY `patient_id` (`patient_id`),
  ADD KEY `schedule_id` (`schedule_id`);

ALTER TABLE `audit_logs`
  ADD PRIMARY KEY (`id`),
  ADD KEY `idx_audit_created` (`created_at`),
  ADD KEY `idx_audit_user` (`user_id`);

ALTER TABLE `password_reset_otps`
  ADD PRIMARY KEY (`id`),
  ADD UNIQUE KEY `uniq_otp_token_hash` (`token_hash`),
  ADD KEY `idx_otp_user` (`user_id`),
  ADD KEY `idx_otp_expires` (`expires_at`);

--
-- AUTO_INCREMENT for dumped tables
--

ALTER TABLE `households`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=4;

ALTER TABLE `notices`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=5;

ALTER TABLE `patients`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=5;

ALTER TABLE `schedules`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=2;

ALTER TABLE `schedule_attendance`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=1;

ALTER TABLE `staff_codes`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=1;

ALTER TABLE `users`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=2;

ALTER TABLE `visits`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=4;

ALTER TABLE `audit_logs`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=1;

ALTER TABLE `password_reset_otps`
  MODIFY `id` int(11) NOT NULL AUTO_INCREMENT, AUTO_INCREMENT=1;

--
-- Constraints for dumped tables
--

ALTER TABLE `notices`
  ADD CONSTRAINT `notices_ibfk_1` FOREIGN KEY (`schedule_id`) REFERENCES `schedules` (`id`) ON DELETE CASCADE,
  ADD CONSTRAINT `notices_ibfk_2` FOREIGN KEY (`household_id`) REFERENCES `households` (`id`) ON DELETE CASCADE,
  ADD CONSTRAINT `notices_ibfk_3` FOREIGN KEY (`patient_id`) REFERENCES `patients` (`id`) ON DELETE CASCADE;

ALTER TABLE `patients`
  ADD CONSTRAINT `patients_ibfk_1` FOREIGN KEY (`household_id`) REFERENCES `households` (`id`) ON DELETE SET NULL;

ALTER TABLE `schedule_attendance`
  ADD CONSTRAINT `sa_ibfk_schedule` FOREIGN KEY (`schedule_id`) REFERENCES `schedules` (`id`) ON DELETE CASCADE,
  ADD CONSTRAINT `sa_ibfk_patient` FOREIGN KEY (`patient_id`) REFERENCES `patients` (`id`) ON DELETE CASCADE,
  ADD CONSTRAINT `sa_ibfk_visit` FOREIGN KEY (`visit_id`) REFERENCES `visits` (`id`) ON DELETE SET NULL;

ALTER TABLE `visits`
  ADD CONSTRAINT `visits_ibfk_1` FOREIGN KEY (`patient_id`) REFERENCES `patients` (`id`) ON DELETE CASCADE,
  ADD CONSTRAINT `visits_ibfk_2` FOREIGN KEY (`schedule_id`) REFERENCES `schedules` (`id`) ON DELETE SET NULL;

ALTER TABLE `password_reset_otps`
  ADD CONSTRAINT `otp_ibfk_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE;
COMMIT;

/*!40101 SET CHARACTER_SET_CLIENT=@OLD_CHARACTER_SET_CLIENT */;
/*!40101 SET CHARACTER_SET_RESULTS=@OLD_CHARACTER_SET_RESULTS */;
/*!40101 SET COLLATION_CONNECTION=@OLD_COLLATION_CONNECTION */;
